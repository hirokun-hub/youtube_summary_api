"""JobRunner：1分ごとに次の1本を取り出し、字幕 → 要約 → ドキュメントの順に進める（設計書001 §4・§5-2・§6-2）。

保存済みの段階は飛ばして続きから進める（字幕があれば字幕 API を、要約があれば OpenAI を呼ばない。
ドキュメント ID があれば作らない。「作成中」なのに ID が無ければ、照合してから作るかを決める）。
規則そのものは JobStore にあり、ここは結果に応じて JobStore の操作を選ぶだけ。
"""

import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

from docs_worker import document_builder
from docs_worker.google_docs_publisher import GoogleError
from docs_worker.job_store import (
    CREATE_ERROR_LIMIT,
    PAUSE_REASON_GOOGLE_AUTH,
    PAUSE_REASON_GOOGLE_DOWN,
    PAUSE_REASON_OPENAI,
    CheckAction,
    CreationState,
    DocKind,
    FailureOutcome,
    Job,
    JobStore,
    Stage,
    TransientAction,
)
from docs_worker.models import CaptionResult, SearchResult, SummaryOutcome

logger = logging.getLogger(__name__)


# 字幕 API の予約の書き直しの上限（SQLite の書き込みが毎回遅いときに、順番係が先へ進めなくならないように）
CAPTION_RESERVATION_ATTEMPTS = 3
CAPTION_MARGIN_MAX_SECONDS = 300.0  # 延ばす余裕の上限（予約が先へ行きすぎないように）


class Result:
    """run_once が返す、その1回で起きたこと（ログとテスト用）。"""
    IDLE = "idle"
    COMPLETED = "completed"
    FAILED_FINAL = "failed_final"
    FAILED_NO_DOCUMENT = "failed_no_document"
    COMPLETED_LAYOUT_FAILED = "completed_layout_failed"
    RETRY = "retry"
    DEFERRED = "deferred"
    TRANSIENT = "transient"
    PAUSED = "paused"
    CHECK_WAIT = "check_wait"
    ERROR = "error"


_FAILURE_TO_RESULT = {
    FailureOutcome.RETRY: Result.RETRY,
    FailureOutcome.FAILED_NO_DOCUMENT: Result.FAILED_NO_DOCUMENT,
    FailureOutcome.COMPLETED_LAYOUT_FAILED: Result.COMPLETED_LAYOUT_FAILED,
    FailureOutcome.FAILED_FINAL: Result.FAILED_FINAL,
}


class _Paused(Exception):
    pass




class JobRunner:
    def __init__(self, store: JobStore, caption_client, summarizer, publisher, jpy_per_usd: float,
                 clock: Callable[[], datetime] | None = None, interval_seconds: float = 60.0,
                 monotonic: Callable[[], float] = time.monotonic, caption_margin_seconds: float = 1.0,
                 wait: Callable[[float], object] | None = None):
        self._store = store
        self._caption = caption_client
        self._summarizer = summarizer
        self._publisher = publisher
        self._jpy_per_usd = jpy_per_usd
        self._clock = clock or (lambda: datetime.now(timezone.utc))
        self._interval = float(interval_seconds)
        self._monotonic = monotonic
        # 字幕 API の予約に足す余裕（秒）。予約の書き込みがこの秒数を超えて待たされたら、予約を書き直してから呼ぶ
        self._caption_margin = float(caption_margin_seconds)
        self._caption_margin_learned = self._caption_margin  # 書き込みの遅さに合わせて延ばした余裕
        self._force_probe = False
        self._last_caption_call: float | None = None
        self._caption_allowed_mono: float | None = None  # 字幕 API を次に呼んでよい時刻（止まらない時計。動いている間だけ）
        self._stop = threading.Event()
        self._wake = threading.Event()  # 受付があったら、次の周回を待たずに起きる（wake）
        self._halt = False  # シグナルの受け取りが立てる「新しい1本を始めない」の印（request_stop）
        self._wait = wait or self._sleep  # 次の周回まで待つ（テストでは時計を進める関数を渡す）

    # --- 起動と停止 ---

    def startup(self, now: datetime | None = None) -> None:
        """起動時：処理中のままの1本を待ちの先頭へ戻し、一時停止中なら次の1回ですぐ確かめる。"""
        now = now or self._clock()
        count = self._store.requeue_interrupted(now)
        if count:
            logger.info("再起動で中断していた %d 本を待ちの先頭へ戻しました", count)
        if self._store.pause_state().paused:
            logger.info("一時停止中のため、起動直後に1回確かめます")
            self._force_probe = True

    def request_stop(self) -> None:
        """シグナルの受け取りの中から呼ぶ。新しい1本を始めないよう、印を立てるだけ（ロックを取らない）。

        シグナルの受け取りは、受付が wake() でロックを持っている最中の同じスレッドに割り込むことがある。
        ここで Event.set() を呼ぶと、同じロックを取り直そうとして固まるので、呼ばない。
        待っている順番係を起こして終わらせるのは、ふつうの実行の流れ（終了処理の stop()）が行う。"""
        self._halt = True

    def _stopping(self) -> bool:
        return self._halt or self._stop.is_set()

    def stop(self) -> None:
        self._halt = True
        self._stop.set()
        self._wake.set()

    def wake(self) -> None:
        """受付があったときに呼ぶ。待っている順番係を起こし、次の周回をすぐ始めさせる（1本目を最長1分待たせない）。
        1本の処理の途中で呼ばれたときは、その処理が終わった直後に次の周回へ進む。
        字幕 API の1分の間隔は、字幕を呼ぶ直前の予約の確かめ（_fetch_caption）が守るので、起こしても破らない。"""
        self._wake.set()

    def _sleep(self, seconds: float) -> None:
        """次の周回まで待つ。wake() か stop() で早く起きる。"""
        self._wake.wait(seconds)
        self._wake.clear()

    def run_forever(self) -> None:
        """1分ごとに1回動く。字幕 API の呼び出しの間は、少なくとも1分あける。"""
        self.startup()
        while not self._stopping():
            started = self._monotonic()
            try:
                self.run_once()
            except Exception:  # ループは止めない
                logger.exception("順番係の1回分で想定外のエラー")
            try:
                seconds = self._seconds_until_next_run(started)
            except Exception:  # 起きる時刻の計算で何が起きても、ループは止めない
                logger.exception("次の周回の時刻を決められなかったので、ふだんの間隔で進みます")
                seconds = self._interval
            self._wait(seconds)

    def _seconds_until_next_run(self, started: float) -> float:
        """次の周回まで待つ秒数。ふだんは周回の開始から1分。

        字幕 API の予約（SQLite に残した「次に呼んでよい時刻」）がそれより早く来るときは、予約の時刻に起きる
        （予約の手前で字幕を見送った1本を、さらに1分待たせないため）。予約で起きる時刻を遅らせることはしない：
        字幕を取り終えて要約や書き出しに進める1本は、ふだんどおり1分ごとに進める。字幕 API の1分の間隔は、
        字幕を呼ぶ直前の予約の確かめ（_fetch_caption）が守る。
        予約が読めなかったときは、ログを残してふだんの間隔で次の周回へ進む（順番係は止めない）。
        """
        mono_now = self._monotonic()
        wake_at = started + self._interval
        try:
            allowed_at = self._store.caption_next_allowed_at()
            until_allowed = (allowed_at - self._clock()).total_seconds() if allowed_at else None
        except Exception:
            logger.exception("字幕 API の予約を読めなかったので、ふだんの間隔で次の周回へ進みます")
            until_allowed = None
        if until_allowed is not None and until_allowed > 0:
            wake_at = min(wake_at, mono_now + until_allowed)
        # 待ちの1本が始められる時刻（一時的な失敗のあとの待ち・字幕の予約）が先に来るときも、その時刻に起きる。
        # もう始められる1本があれば（別の1本を処理している間に時刻が来た）、すぐ次の周回へ進む
        # （状態ページの「次の1本まで あと◯秒」が0になったら、すぐ始めるため）。一時停止中は、確かめの間隔に任せる
        try:
            until_start = self._store.seconds_until_queued_can_start(self._clock())
            if until_start is not None:
                wake_at = min(wake_at, mono_now + until_start)
        except Exception:
            logger.exception("待ちの1本が始められる時刻を読めなかったので、ふだんの間隔で次の周回へ進みます")
        return max(1.0, wake_at - mono_now)

    # --- 1回分 ---

    def run_once(self, now: datetime | None = None) -> str:
        if self._stopping():
            # 止まり始めたあとは、新しい1本を取り出さない（外部 API も呼ばない）。止まる間際に受け付けた1本は、
            # 待ちに残り、次の起動で1回だけ処理する（始めてすぐ止まると、同じ要約をもう一度頼むことになるため）
            return Result.IDLE
        now = now or self._clock()
        self._run_duplicate_checks(now)
        # 重複の探し直し（Drive への問い合わせ）に時間がかかっても、取り出しと確かめの時刻はいまの時刻で決める
        now = self._after(now)
        if self._stopping():
            # 重複の探し直しを待っている間に止まり始めた。ここでも、新しい1本を取り出さない
            return Result.IDLE
        job = self._store.claim_next(now, force_probe=self._force_probe)
        if job is None:
            # 起動直後の確かめは、止めた1本の予定（照合の時刻など）が来るまで持ち越す
            return Result.IDLE
        self._force_probe = False
        try:
            result = self._process(job, now)
        except _Paused:
            result = Result.PAUSED
        except Exception:
            logger.exception("1本の処理で想定外のエラー: job_id=%s", job.job_id)
            result = self._record_unexpected(job.job_id, now)
        # 一時停止を解くのは JobStore（要約・文書IDの保存や完了と同じ書き込みの中）だけ。ここでは解かない
        logger.info("処理の結果: job_id=%s 結果=%s", job.job_id, result)
        return result

    def _after(self, now: datetime) -> datetime:
        """外部 API の応答を受けた時点の時刻（処理の開始時刻より前には戻さない）。"""
        return max(now, self._clock())

    def _record_unexpected(self, job_id: str, now: datetime) -> str:
        # 例外は外部 API の応答のあとに起きることもある。やり直しの時刻は、いまの時刻から数える
        now = self._after(now)
        try:
            job = self._store.get_job(job_id)
            if job.creation_state == CreationState.CREATING and not job.document_id:
                # 作成の要求を出したあとかもしれない。作り直さずに照合へ回す
                self._store.record_creation_outcome(job_id, CreationState.UNKNOWN, now)
                return Result.CHECK_WAIT
            if job.doc_kind in (DocKind.CAPTION_FAILED, DocKind.SUMMARY_FAILED) or job.summary:
                stage = Stage.FINISH if job.document_id else Stage.CREATE
            elif job.caption:
                stage = Stage.SUMMARY
            else:
                stage = Stage.CAPTION
            # 失敗ドキュメントを作ると決まったら、種類の保存と1分後への後回しを同じ書き込みで行う
            outcome = self._store.record_failure(job_id, stage, {"error_code": "UNEXPECTED_ERROR"}, now,
                                                 defer_on_make=True)
            if outcome == FailureOutcome.MAKE_FAILURE_DOCUMENT:
                return Result.RETRY
            return _FAILURE_TO_RESULT.get(outcome, Result.ERROR)
        except Exception:
            logger.exception("想定外のエラーの記録にも失敗: job_id=%s", job_id)
            return Result.ERROR

    def _run_duplicate_checks(self, now: datetime) -> None:
        """作り直した1本の、完了30分後の探し直し。ファイルは消さず、重複を記録するだけ。"""
        for job in self._store.due_duplicate_checks(now):
            try:
                result = self._publisher.find_document_by_job_id(job.job_id)
            except Exception:
                result = SearchResult(SearchResult.UNKNOWN)
            # 次の探し直しは、この検索の応答を受けた時刻から数える（Retry-After を応答時間の分だけ短くしない）
            added = self._store.record_duplicate_check(job.job_id, result, self._after(now))
            if added:
                logger.warning("同じ job_id のドキュメントが重複しています: job_id=%s 重複=%s", job.job_id, added)

    # --- 1本の処理 ---

    def _process(self, job: Job, now: datetime) -> str:
        if job.doc_kind in (DocKind.CAPTION_FAILED, DocKind.SUMMARY_FAILED):
            return self._write_document(job, now)

        if job.caption is None:
            result = self._fetch_caption(job, now)
            if result is not None:
                return result
            job = self._store.get_job(job.job_id)
            if job.doc_kind == DocKind.CAPTION_FAILED:
                return self._write_document(job, now)

        if job.summary is None:
            result = self._summarize(job, now)
            if result is not None:
                return result
            job = self._store.get_job(job.job_id)
            if job.doc_kind == DocKind.SUMMARY_FAILED:
                return self._write_document(job, now)

        return self._write_document(job, now)

    def _fetch_caption(self, job: Job, now: datetime) -> str | None:
        """字幕を取る。続けてよいときは None、ここで止めるときは結果を返す。"""
        # 間隔の比較と、次に呼んでよい時刻の保存は、呼ぶ直前の時刻で行う（周回の先頭の時刻を使い回さない）
        now = self._after(now)
        # 字幕 API を次に呼んでよい時刻（SQLite に残してあるので、再起動の直後でも守る）
        allowed_at = self._store.caption_next_allowed_at()
        if allowed_at and now < allowed_at:
            self._store.defer_without_counting(job.job_id, allowed_at, now, reason="CAPTION_PACING")
            return Result.DEFERRED
        # 動いている間は、止まらない時計（monotonic）でも、前の呼び出しから1分たったことを確かめる。
        # 壁の時計が先へ直されると、SQLite の予約だけでは1分たったように見えるため（再起動をまたぐ分は、上の予約が守る）
        if self._caption_allowed_mono is not None:
            short = self._caption_allowed_mono - self._monotonic()
            if short > 0:
                retry_at = now + timedelta(seconds=short)
                self._store.set_caption_next_allowed_at(retry_at)
                self._store.defer_without_counting(job.job_id, retry_at, now, reason="CAPTION_PACING")
                return Result.DEFERRED
        # 1分の間隔は、api と同じく「要求を出した時刻」から数える（api は受け取った時点で数え始める）。
        # 呼び出しの前に、次に呼んでよい時刻を残す（応答を待つ間に止まっても間隔が失われない）
        # SQLite の書き込みが待たされても、予約した時刻が「実際に呼ぶ時刻＋1分」より前にならないようにする：
        # 予約は「いま＋1分＋余裕」で書き、書き込みを終えたあとに時計を取り直す。書き込みに余裕より長くかかって
        # いたら、取り直した時刻で予約を書き直す（呼ぶのは、余裕の中で書き込みを終えられたときだけ）。
        # 書き直しは回数に上限を置き、停止の要求も毎回見る。上限に達したら字幕を呼ばずに後回しにして、次の周回へ進む
        # 余裕は、実際にかかった書き込みの時間に合わせて延ばす（書き込みがいつも遅くても、成功する限り先へ進む）。
        # 延ばした余裕は次の周回にも引き継ぐ。予約が「実際に呼ぶ時刻＋1分」より前にならない条件は変わらない
        margin = self._caption_margin_learned
        for _ in range(CAPTION_RESERVATION_ATTEMPTS):
            reserved_until = now + timedelta(seconds=self._interval + margin)
            self._store.set_caption_next_allowed_at(reserved_until)
            written = self._after(now)
            took = (written - now).total_seconds()
            if took <= margin:
                # 書き込みが元の余裕の中で戻ったら、延ばした余裕を元に戻す（1回遅かっただけで、ずっと遅くしない）
                self._caption_margin_learned = (self._caption_margin if took <= self._caption_margin
                                                else min(margin, CAPTION_MARGIN_MAX_SECONDS))
                break
            margin = max(margin, took * 2)  # 次の書き込みも同じくらいかかっても収まるように
            self._caption_margin_learned = min(margin, CAPTION_MARGIN_MAX_SECONDS)
            now = written
            if self._stopping():
                break
        else:
            written = None
        if written is None or self._stopping():
            logger.warning("字幕 API の予約の書き込みが続けて遅いか、停止の要求があったので、この1本を後回しにします")
            self._store.defer_without_counting(job.job_id, reserved_until, self._after(now), reason="CAPTION_PACING")
            return Result.DEFERRED
        self._last_caption_call = self._monotonic()
        self._caption_allowed_mono = self._last_caption_call + self._interval
        # 字幕 API を呼んだ時刻をログに残す（1分に1本を e2e で確かめるため。E2E-04）
        logger.info("字幕 API を呼びます: job_id=%s", job.job_id)
        caption = self._caption.fetch(job.video_id)
        # 待ち時間（retry_after・一時的な失敗の待ち・やり直しの1分）は、応答を受けた時刻から数える
        now = self._after(now)
        if caption.kind == CaptionResult.OK:
            self._store.save_caption(job.job_id, caption.payload, now)
            return None
        if caption.kind == CaptionResult.WAIT:
            # api に断られた呼び出しは api の1分に数えられない。次に呼んでよい時刻は api が返した retry_after に合わせる
            retry_at = now + timedelta(seconds=caption.retry_after or 60)
            # 断られた呼び出しは api の1分に数えられない。止まらない時計の側も、api が返した待ち時間に合わせる
            self._caption_allowed_mono = self._monotonic() + float(caption.retry_after or 60)
            self._store.defer_caption_rate_limited(job.job_id, retry_at, now)  # 間隔と後回しを1回の書き込みで
            return Result.DEFERRED
        if caption.kind == CaptionResult.TRANSIENT:
            outcome = self._store.record_transient_error(job.job_id, Stage.CAPTION, None, now)
            if outcome.action == TransientAction.WAIT:
                return Result.TRANSIENT
            # 上限：失敗1回は JobStore が同じ書き込みで記録済み
            return None if outcome.failure_outcome == FailureOutcome.MAKE_FAILURE_DOCUMENT else \
                _FAILURE_TO_RESULT[outcome.failure_outcome]
        return self._count_failure(job.job_id, Stage.CAPTION,
                                   {"error_code": caption.error_code, "metadata": caption.payload}, now)

    def _summarize(self, job: Job, now: datetime) -> str | None:
        outcome = self._summarizer.summarize(job.caption)
        now = self._after(now)
        if outcome.kind == SummaryOutcome.OK:
            self._store.save_summary(
                job.job_id,
                {"summary_markdown": outcome.summary_markdown, "overview": outcome.overview, "chapters": outcome.chapters},
                {"usage": outcome.usage, "cost_usd": outcome.cost_usd, "seconds": outcome.seconds},
                now,
            )
            return None
        # 費用・一時停止・待ち・失敗1回（上限のときの Retry-After を含む）を、1回の書き込みで記録する
        recorded = self._store.record_summary_failure(
            job.job_id, outcome.kind,
            {"usage": outcome.usage, "cost_usd": outcome.cost_usd, "seconds": outcome.seconds},
            outcome.retry_after, outcome.error_code, now)
        if recorded == "paused":
            logger.warning("一時停止します: %s", PAUSE_REASON_OPENAI)
            raise _Paused()
        if recorded == "wait":
            return Result.TRANSIENT
        return None if recorded == FailureOutcome.MAKE_FAILURE_DOCUMENT else _FAILURE_TO_RESULT[recorded]

    def _count_failure(self, job_id: str, stage: str, failure: dict, now: datetime,
                       retry_after: float | None = None) -> str | None:
        """字幕・要約の失敗を数える。2回目なら None を返し、呼び出し元が失敗ドキュメントへ進む。"""
        outcome = self._store.record_failure(job_id, stage, failure, now, retry_after=retry_after)
        if outcome == FailureOutcome.MAKE_FAILURE_DOCUMENT:
            return None
        return _FAILURE_TO_RESULT[outcome]

    def _pause(self, reason: str, job_id: str, now: datetime) -> None:
        logger.warning("一時停止します: %s", reason)
        self._store.pause(reason, now, job_id=job_id)
        raise _Paused()

    # --- ドキュメント ---

    def _draft(self, job: Job):
        kind = job.doc_kind or DocKind.SUMMARY
        if kind == DocKind.SUMMARY:
            record = {"summary_seconds": job.summary_seconds, "cost_usd": job.cost_usd, "jpy_per_usd": self._jpy_per_usd}
            return document_builder.build_summary_document(job.caption, job.summary, record, job.video_id)
        return document_builder.build_failure_document(job.caption or job.failure_metadata, job.failure_history,
                                                       kind, job.video_id)

    def _write_document(self, job: Job, now: datetime) -> str:
        # 照合の予定・作り直してよい時刻の比較や、結果不明の時刻は、この段階に入った時刻で決める
        now = self._after(now)
        kind = job.doc_kind or DocKind.SUMMARY
        document_id = job.document_id

        if document_id is None and job.creation_state == CreationState.CREATING:
            # 作成の途中で止まった：結果が分からないので、作り直さず照合へ
            self._store.record_creation_outcome(job.job_id, CreationState.UNKNOWN, now)
            return Result.CHECK_WAIT

        if document_id is None and job.creation_state == CreationState.UNKNOWN and not job.recreate_allowed:
            if job.next_check_at and now < job.next_check_at:
                # 照合の予定より前には検索しない（予定前の検索を4回の照合に数えないため）
                self._store.defer_without_counting(job.job_id, job.next_check_at, now, reason="CREATION_UNKNOWN")
                return Result.CHECK_WAIT
            try:
                search = self._publisher.find_document_by_job_id(job.job_id)
            except GoogleError as exc:
                if exc.kind == GoogleError.AUTH_EXPIRED:
                    self._pause(PAUSE_REASON_GOOGLE_AUTH, job.job_id, self._after(now))
                search = SearchResult(SearchResult.UNKNOWN)
            now = self._after(now)  # 次の照合は、この照合の応答を受けた時刻から数える
            check = self._store.record_creation_check(job.job_id, search, now)
            if check.action == CheckAction.USE_FOUND:
                document_id = check.document_id
                if check.duplicate_ids:
                    logger.warning("照合で重複が見つかりました: job_id=%s 重複=%s", job.job_id, list(check.duplicate_ids))
            elif check.action == CheckAction.WAIT:
                return Result.CHECK_WAIT
            # RECREATE はそのまま作り直しへ

        if document_id is None:
            not_before = self._store.get_job(job.job_id).recreate_not_before
            if not_before and now < not_before:
                # 結果不明の 503 で「この時刻まで待て」と言われている。照合が済んでも、その時刻までは作り直さない
                self._store.defer_without_counting(job.job_id, not_before, now, reason="CREATE_RETRY_AFTER")
                return Result.TRANSIENT
            draft = self._draft(job)
            self._store.mark_document_creation_started(job.job_id, kind, now)
            try:
                document_id = self._publisher.create_document(draft, job.job_id)
            except GoogleError as exc:
                # 結果不明の時刻は、作成の応答（またはタイムアウト）を受けた時点にする
                return self._handle_create_error(job.job_id, exc, self._after(now))
            now = self._after(now)
            self._store.record_creation_outcome(job.job_id, CreationState.CREATED, now, document_id=document_id)

        try:
            self._publisher.finish_layout(document_id, document_builder.thumbnail_candidates(job.video_id))
        except GoogleError as exc:
            return self._handle_finish_error(job.job_id, exc, self._after(now))
        now = self._after(now)

        job = self._store.get_job(job.job_id)
        record = {
            "summary_model": document_builder.SUMMARY_MODEL_LABEL if kind == DocKind.SUMMARY else None,
            "summary_seconds": job.summary_seconds,
            "cost_usd": job.cost_usd or 0.0,
            "cost_jpy": round((job.cost_usd or 0.0) * self._jpy_per_usd, 2),
            "jpy_per_usd": self._jpy_per_usd,
        }
        done = self._store.complete(job.job_id, record, now)
        return Result.COMPLETED if done.status == "completed" else Result.FAILED_FINAL

    def _handle_create_error(self, job_id: str, exc: GoogleError, now: datetime) -> str:
        if exc.creation_unknown:
            logger.warning("作成の結果が分かりません（照合します）: job_id=%s %s", job_id, exc.error_code)
            streak = self._store.record_creation_outcome(job_id, CreationState.UNKNOWN, now,
                                                         retry_after=exc.retry_after)
            if streak >= CREATE_ERROR_LIMIT:
                # Google 側の不調が続いている。停止は JobStore が8回目の保存と同じ書き込みで済ませている。
                # 結果不明のまま止めるので、再開後は照合から始まる
                logger.warning("一時停止します: %s", PAUSE_REASON_GOOGLE_DOWN)
                raise _Paused()
            return Result.CHECK_WAIT
        # 「断られた」の保存と、一時停止・待ち・失敗1回を1回の書き込みで記録する
        recorded = self._store.record_create_rejected(job_id, exc.kind, exc.retry_after, exc.error_code, now)
        if recorded == "paused":
            logger.warning("一時停止します: %s", PAUSE_REASON_GOOGLE_AUTH if exc.kind == GoogleError.AUTH_EXPIRED
                           else PAUSE_REASON_GOOGLE_DOWN)
            raise _Paused()
        if recorded == "wait":
            return Result.TRANSIENT
        return _FAILURE_TO_RESULT[recorded]

    def _handle_finish_error(self, job_id: str, exc: GoogleError, now: datetime) -> str:
        if exc.kind == GoogleError.AUTH_EXPIRED:
            self._pause(PAUSE_REASON_GOOGLE_AUTH, job_id, now)
        if exc.kind == GoogleError.TRANSIENT:
            outcome = self._store.record_transient_error(job_id, Stage.FINISH, exc.retry_after, now)
            if outcome.action == TransientAction.WAIT:
                return Result.TRANSIENT
            return (Result.COMPLETED_LAYOUT_FAILED if outcome.action == TransientAction.COMPLETED_LAYOUT_FAILED
                    else Result.FAILED_FINAL)
        outcome = self._store.record_failure(job_id, Stage.FINISH, {"error_code": exc.error_code}, now)
        return _FAILURE_TO_RESULT[outcome]
