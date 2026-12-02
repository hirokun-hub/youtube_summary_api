"""設計書001 step 6-1: JobRunner（時計と偽物の部品を渡して run_once を1回ずつ動かす）。"""

from datetime import datetime, timedelta, timezone

import pytest

from docs_worker.google_docs_publisher import GoogleError
from docs_worker.job_runner import JobRunner, Result
from docs_worker.job_store import (
    PAUSE_REASON_GOOGLE_AUTH,
    PAUSE_REASON_GOOGLE_DOWN,
    PAUSE_REASON_OPENAI,
    CreationState,
    DocKind,
    JobStatus,
    JobStore,
    Stage,
)
from docs_worker.models import CaptionResult, FoundFile, SearchResult, SummaryOutcome

T0 = datetime(2026, 11, 28, 3, 0, 0, tzinfo=timezone.utc)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


CAPTION_PAYLOAD = {
    "success": True, "title": "動画タイトル", "channel_name": "ch", "upload_date": "2026-11-20",
    "duration": 600, "duration_string": "10:00", "transcript": "[00:00:01] こんにちは",
    "transcript_language": "ja", "is_generated": False, "quota": {"consumed_units_today": 3, "remaining_units_estimate": 9997},
}
OK_CAPTION = CaptionResult(CaptionResult.OK, payload=CAPTION_PAYLOAD)
OK_SUMMARY = SummaryOutcome(SummaryOutcome.OK, summary_markdown="## 結論\n本文", overview="概要",
                            chapters=[{"start": "00:01", "label": "a"}], usage={"input": 1, "cached": 0,
                                                                               "cache_write": 0, "output": 1},
                            cost_usd=0.023, seconds=40.0)


class Crash(BaseException):
    """プロセスが止まったことの代わり（run_once の except Exception では捕まらない）。"""


class FakeCaption:
    def __init__(self, *plan):
        self.plan = list(plan)
        self.calls = []

    def fetch(self, video_id):
        self.calls.append(video_id)
        return self.plan.pop(0) if self.plan else OK_CAPTION


class FakeSummarizer:
    def __init__(self, *plan):
        self.plan = list(plan)
        self.calls = 0

    def summarize(self, caption):
        self.calls += 1
        item = self.plan.pop(0) if self.plan else OK_SUMMARY
        if isinstance(item, BaseException):
            raise item
        return item


class FakeDrive:
    """Drive/Docs の代わり。作成は計画どおりに振る舞い、検索は見えるようになったファイルだけ返す。"""

    def __init__(self):
        self.files = []
        self.create_plan = []
        self.finish_plan = []
        self.search_plan = []
        self.create_calls = []
        self.finish_calls = []
        self.find_calls = []
        self.visible_after = 0
        self.now = T0

    def create_document(self, draft, job_id):
        self.create_calls.append(draft)
        action = self.create_plan.pop(0) if self.create_plan else "ok"
        if isinstance(action, BaseException):
            raise action
        if action in ("ok", "unknown_created"):
            fid = f"DOC{len(self.files) + 1}"
            self.files.append({"id": fid, "job_id": job_id, "created": self.now,
                               "visible": self.now + timedelta(seconds=self.visible_after)})
            if action == "ok":
                return fid
            raise GoogleError(GoogleError.TRANSIENT, 504, None, creation_unknown=True)
        if action == "unknown_lost":
            raise GoogleError(GoogleError.TRANSIENT, None, "network", creation_unknown=True)
        raise AssertionError(action)

    def finish_layout(self, document_id, candidates):
        self.finish_calls.append(document_id)
        plan = self.finish_plan.get(document_id, []) if isinstance(self.finish_plan, dict) else self.finish_plan
        item = plan.pop(0) if plan else True
        if isinstance(item, BaseException):
            raise item
        return item

    def find_document_by_job_id(self, job_id):
        self.find_calls.append(self.now)
        if self.search_plan:
            item = self.search_plan.pop(0)
            if isinstance(item, BaseException):
                raise item
            return item
        hits = [f for f in self.files if f["job_id"] == job_id and f["visible"] <= self.now]
        if not hits:
            return SearchResult(SearchResult.NOT_FOUND)
        return SearchResult(SearchResult.FOUND, tuple(FoundFile(f["id"], f["created"].isoformat()) for f in hits))

    def docs_for(self, job_id):
        return [f["id"] for f in self.files if f["job_id"] == job_id]


class Harness:
    def __init__(self, tmp_path, caption=None, summarizer=None, drive=None, path=None):
        self.path = path or tmp_path / "w.db"
        self.store = JobStore(self.path)
        self.caption = caption or FakeCaption()
        self.summarizer = summarizer or FakeSummarizer()
        self.drive = drive or FakeDrive()
        self.clock_now = T0  # 外部 API の応答に時間がかかったことを表すため、テストの中で進められる時計
        self.runner = self._runner()

    def _runner(self):
        # 余裕0：テストの時計は書き込みの間に進まないので、60秒ちょうどの刻みで確かめられる（余裕ありは別のテストで確かめる）
        # 止まらない時計も、テストの時計と一緒に進める（字幕 API の1分は、両方の時計で確かめるため）
        return JobRunner(self.store, self.caption, self.summarizer, self.drive, 155.0, clock=lambda: self.clock_now,
                         caption_margin_seconds=0, monotonic=lambda: (self.clock_now - T0).total_seconds())

    def restart(self, t):
        """worker の再起動：同じ DB を開き直し、起動時の処理をする。"""
        self.store = JobStore(self.path)
        self.runner = self._runner()
        self.runner.startup(at(t))

    def add(self, *ids):
        refs = [(i, f"https://youtu.be/{i}") for i in ids]
        return [a["job_id"] for a in self.store.add_videos(refs, T0).accepted]

    def run(self, t):
        self.drive.now = at(t)
        self.clock_now = at(t)
        return self.runner.run_once(at(t))

    def job(self, job_id):
        return self.store.get_job(job_id)


V1, V2, V3 = "aaaaaaaaaaa", "bbbbbbbbbbb", "ccccccccccc"


# --- 通常 ---

def test_jr_normal_flow(tmp_path):
    h = Harness(tmp_path)
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.COMPLETED
    job = h.job(job_id)
    assert job.status == JobStatus.COMPLETED and job.document_id == "DOC1"
    assert h.caption.calls == [V1] and h.summarizer.calls == 1
    assert h.drive.create_calls[0].name == "動画タイトル ｜ ch ｜ 2026-11-20"
    assert h.drive.finish_calls == ["DOC1"]
    assert job.processing_record["cost_jpy"] == pytest.approx(0.023 * 155, abs=0.01)
    assert h.run(60) == Result.IDLE


# --- 要約だけの失敗 ---

def test_jr_summary_only_failure_then_summary_failed_document(tmp_path):
    failed = SummaryOutcome(SummaryOutcome.FAILED, error_code="OPENAI_400")
    h = Harness(tmp_path, summarizer=FakeSummarizer(failed, failed))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.RETRY
    assert h.run(61) == Result.FAILED_FINAL
    assert h.caption.calls == [V1]  # やり直しで字幕 API を呼ばない
    job = h.job(job_id)
    assert job.status == JobStatus.FAILED and job.doc_kind == DocKind.SUMMARY_FAILED
    assert job.document_id == "DOC1"  # ドキュメントIDを保存してから確定
    assert h.drive.create_calls[0].name.startswith("【要約失敗】")
    assert "こんにちは" in h.drive.create_calls[0].html


def test_jr_caption_failed_document(tmp_path):
    failed = CaptionResult(CaptionResult.FAILED, payload={"title": "字幕なし"}, error_code="TRANSCRIPT_DISABLED")
    h = Harness(tmp_path, caption=FakeCaption(failed, failed))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.RETRY
    assert h.run(61) == Result.FAILED_FINAL
    job = h.job(job_id)
    assert job.doc_kind == DocKind.CAPTION_FAILED and job.document_id
    draft = h.drive.create_calls[0]
    assert draft.name.startswith("【文字起こし失敗】字幕なし") and h.summarizer.calls == 0


# --- CLIENT_RATE_LIMITED ---

def test_jr_client_rate_limited_not_counted(tmp_path):
    h = Harness(tmp_path, caption=FakeCaption(CaptionResult(CaptionResult.WAIT, retry_after=30,
                                                            error_code="CLIENT_RATE_LIMITED")))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.DEFERRED
    assert h.job(job_id).caption_failures == 0
    assert h.run(20) == Result.IDLE
    assert h.run(30) == Result.COMPLETED


# --- 字幕1回失敗 → 字幕成功・要約1回失敗 ---

def test_jr_caption_fail_then_summary_fail_not_final(tmp_path):
    failed_caption = CaptionResult(CaptionResult.FAILED, error_code="RATE_LIMITED")
    failed_summary = SummaryOutcome(SummaryOutcome.FAILED, error_code="OPENAI_400")
    h = Harness(tmp_path, caption=FakeCaption(failed_caption), summarizer=FakeSummarizer(failed_summary))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.RETRY
    assert h.run(61) == Result.RETRY
    job = h.job(job_id)
    assert job.status == JobStatus.RETRY_WAIT and job.caption_failures == 1 and job.summary_failures == 1
    assert h.run(122) == Result.COMPLETED
    assert len(h.caption.calls) == 2  # 次のやり直しは要約から
    assert h.summarizer.calls == 2


# --- 一時停止 ---

def test_jr_openai_exhausted_pauses_and_probe_resumes(tmp_path):
    exhausted = SummaryOutcome(SummaryOutcome.EXHAUSTED, error_code="credit_balance_exhausted")
    h = Harness(tmp_path, summarizer=FakeSummarizer(exhausted, exhausted))
    ids = h.add(V1, V2)
    assert h.run(0) == Result.PAUSED
    pause = h.store.pause_state()
    assert pause.paused and pause.reason == PAUSE_REASON_OPENAI
    job = h.job(ids[0])
    assert job.status == JobStatus.QUEUED and job.summary_failures == 0 and job.caption is not None
    assert h.run(60) == Result.IDLE  # 一時停止中はほかの1本も進めない
    assert h.run(1800) == Result.PAUSED  # 30分後の確かめ：まだ切れている（失敗に数えない）
    assert h.job(ids[0]).summary_failures == 0
    assert h.run(3599) == Result.IDLE
    assert h.run(3600) == Result.COMPLETED  # 戻っていれば再開
    assert not h.store.pause_state().paused
    assert h.run(3660) == Result.COMPLETED
    assert len(h.caption.calls) == 2  # 字幕は1本につき1回


def test_jr_paused_at_startup_probes_immediately(tmp_path):
    exhausted = SummaryOutcome(SummaryOutcome.EXHAUSTED, error_code="credit_balance_exhausted")
    h = Harness(tmp_path, summarizer=FakeSummarizer(exhausted))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.PAUSED
    h.restart(100)
    assert h.run(100) == Result.COMPLETED  # 30分を待たずに確かめる


def test_jr_google_auth_expired_pauses(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = [GoogleError(GoogleError.AUTH_EXPIRED, 400, "invalid_grant")]
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.PAUSED
    assert h.store.pause_state().reason == PAUSE_REASON_GOOGLE_AUTH
    job = h.job(job_id)
    assert job.summary_failures == 0 and job.create_failures == 0 and job.status == JobStatus.QUEUED
    h.restart(500)  # 許可を取り直して再起動
    assert h.run(500) == Result.COMPLETED
    assert h.summarizer.calls == 1  # 要約は保存済み


# --- OpenAI の一時的な失敗 ---

def test_jr_openai_transient_uses_retry_after(tmp_path):
    h = Harness(tmp_path, summarizer=FakeSummarizer(SummaryOutcome(SummaryOutcome.TRANSIENT, retry_after=90)))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.TRANSIENT
    assert h.job(job_id).summary_failures == 0
    assert h.run(89) == Result.IDLE
    assert h.run(90) == Result.COMPLETED


def test_jr_openai_503_without_retry_after_eventually_summary_failed(tmp_path):
    transient = SummaryOutcome(SummaryOutcome.TRANSIENT, error_code="OPENAI_503")
    h = Harness(tmp_path, summarizer=FakeSummarizer(*([transient] * 16)))
    (job_id,) = h.add(V1)
    t = 0.0
    results = []
    for _ in range(40):
        result = h.run(t)
        results.append(result)
        if result in (Result.FAILED_FINAL, Result.COMPLETED):
            break
        t += 1801
    job = h.job(job_id)
    assert results[:7] == [Result.TRANSIENT] * 7
    assert results[7] == Result.RETRY  # 8回目で「要約の失敗1回」
    assert job.status == JobStatus.FAILED and job.doc_kind == DocKind.SUMMARY_FAILED  # いつまでも確定しない状態にならない
    assert job.summary_failures == 2


# --- 書き出しの失敗 ---

def test_jr_layout_permanent_twice_completes_with_layout_failed(tmp_path):
    h = Harness(tmp_path)
    h.drive.finish_plan = {"DOC1": [GoogleError(GoogleError.PERMANENT, 400), GoogleError(GoogleError.PERMANENT, 400)]}
    ids = h.add(V1, V2)
    assert h.run(0) == Result.RETRY
    job = h.job(ids[0])
    assert job.summary_failures == 0 and job.document_id == "DOC1"
    assert h.run(60) == Result.COMPLETED  # 次の1本へ進む（一時停止にならない）
    assert h.run(120) == Result.COMPLETED_LAYOUT_FAILED
    job = h.job(ids[0])
    assert job.status == JobStatus.COMPLETED and job.layout_failed and job.document_id == "DOC1"
    assert h.summarizer.calls == 2 and len(h.drive.create_calls) == 2  # やり直しで OpenAI も作成も呼ばない
    assert not h.store.pause_state().paused


def test_jr_layout_503_limit_completes_with_layout_failed(tmp_path):
    h = Harness(tmp_path)
    h.drive.finish_plan = [GoogleError(GoogleError.TRANSIENT, 503)] * 8
    (job_id,) = h.add(V1)
    t, result = 0.0, None
    for _ in range(10):
        result = h.run(t)
        if result != Result.TRANSIENT:
            break
        t += 1801
    assert result == Result.COMPLETED_LAYOUT_FAILED
    job = h.job(job_id)
    assert job.layout_failed and job.document_id == "DOC1" and job.summary_failures == 0
    assert h.summarizer.calls == 1 and len(h.drive.create_calls) == 1
    assert not h.store.pause_state().paused


def test_jr_create_permanent_twice_failed_without_document(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = [GoogleError(GoogleError.PERMANENT, 403, "insufficientFilePermissions")] * 2
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.RETRY
    assert h.run(61) == Result.FAILED_NO_DOCUMENT
    job = h.job(job_id)
    assert job.status == JobStatus.FAILED and job.document_missing and job.summary_failures == 0
    assert h.drive.find_calls == []  # 作れなかったと確定：探さずに作り直す
    assert h.summarizer.calls == 1


def test_jr_create_transient_limit_pauses(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = [GoogleError(GoogleError.TRANSIENT, 429)] * 8
    (job_id,) = h.add(V1)
    t, result = 0.0, None
    for _ in range(10):
        result = h.run(t)
        if result != Result.TRANSIENT:
            break
        t += 1801
    assert result == Result.PAUSED
    assert h.store.pause_state().reason == PAUSE_REASON_GOOGLE_DOWN
    assert h.job(job_id).status == JobStatus.QUEUED


def test_jr_drive_user_rate_limit_twice_then_success(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = [GoogleError(GoogleError.TRANSIENT, 403, "userRateLimitExceeded", retry_after=None)] * 2
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.TRANSIENT
    assert h.run(60) == Result.TRANSIENT
    assert h.run(180) == Result.COMPLETED
    job = h.job(job_id)
    assert job.create_failures == 0 and job.summary_failures == 0 and job.document_id == "DOC1"
    assert h.drive.docs_for(job_id) == ["DOC1"]


# --- 再起動 ---

def test_jr_restart_right_after_summary_failed_decided(tmp_path):
    failed = SummaryOutcome(SummaryOutcome.FAILED, error_code="OPENAI_400")
    h = Harness(tmp_path, summarizer=FakeSummarizer(failed, failed))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.RETRY
    h.drive.create_plan = [Crash()]  # 【要約失敗】が決まった直後、作成の前に止まる
    with pytest.raises(Crash):
        h.run(61)
    h.restart(120)
    result = h.run(120)
    # 作成の要求を出す前に止まった可能性もあるので照合へ（作成中のまま止まったため）
    assert result == Result.CHECK_WAIT
    for t in (180, 420, 1020, 1920):
        result = h.run(t)
    assert result == Result.FAILED_FINAL
    job = h.job(job_id)
    assert job.doc_kind == DocKind.SUMMARY_FAILED and h.drive.create_calls[-1].name.startswith("【要約失敗】")
    assert h.summarizer.calls == 2


def test_jr_restart_after_failure_kind_saved_before_creation(tmp_path):
    """2回目の要約失敗で種類を保存した直後（作成中にする前）に止まっても、【要約失敗】の作成から続く。"""
    failed = SummaryOutcome(SummaryOutcome.FAILED, error_code="OPENAI_400")
    h = Harness(tmp_path, summarizer=FakeSummarizer(failed))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.RETRY
    h.store.claim_next(at(61))
    h.store.record_failure(job_id, Stage.SUMMARY, {"error_code": "OPENAI_400"}, at(61))
    h.restart(100)
    assert h.run(100) == Result.FAILED_FINAL
    assert h.drive.create_calls[0].name.startswith("【要約失敗】")
    assert h.drive.find_calls == []


def test_jr_restart_mid_processing_not_counted(tmp_path):
    h = Harness(tmp_path, summarizer=FakeSummarizer(Crash()))
    ids = h.add(V1, V2)
    with pytest.raises(Crash):
        h.run(0)
    h.restart(30)
    assert h.run(30) == Result.COMPLETED
    job = h.job(ids[0])
    assert job.caption_failures == job.summary_failures == 0
    assert h.drive.docs_for(ids[0]) == ["DOC1"]


# --- 作成の結果が分からない ---

def test_jr_creation_unknown_not_found_only_recreates_after_four_checks(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.CHECK_WAIT
    assert h.run(59) == Result.IDLE
    # 0秒・60秒で「無い」が続いても作り直さない
    assert h.run(60) == Result.CHECK_WAIT and len(h.drive.create_calls) == 1
    assert h.run(299) == Result.IDLE
    assert h.run(300) == Result.CHECK_WAIT
    assert h.run(900) == Result.CHECK_WAIT
    assert len(h.drive.create_calls) == 1
    assert h.run(1800) == Result.COMPLETED  # 30分後の4回目も無い → 作り直す
    assert len(h.drive.create_calls) == 2
    assert h.drive.find_calls == [at(60), at(300), at(900), at(1800)]


def test_jr_creation_unknown_appears_after_61_seconds(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_created"]
    h.drive.visible_after = 61
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.CHECK_WAIT
    assert h.run(60) == Result.CHECK_WAIT  # まだ検索に出ない
    assert h.run(300) == Result.COMPLETED
    assert h.job(job_id).document_id == "DOC1"
    assert h.drive.docs_for(job_id) == ["DOC1"] and len(h.drive.create_calls) == 1


def test_jr_create_504_after_creation_uses_existing(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_created"]
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.CHECK_WAIT
    assert h.run(60) == Result.COMPLETED
    assert h.drive.docs_for(job_id) == ["DOC1"] and len(h.drive.create_calls) == 1


@pytest.mark.parametrize("error", [GoogleError(GoogleError.PERMANENT, 400, "badRequest"),
                                   GoogleError(GoogleError.PERMANENT, 403, "insufficientFilePermissions")])
def test_jr_create_rejected_recreates_without_search(tmp_path, error):
    h = Harness(tmp_path)
    h.drive.create_plan = [error]
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.RETRY
    assert h.job(job_id).creation_state == CreationState.REJECTED
    assert h.run(61) == Result.COMPLETED
    assert h.drive.find_calls == []


def test_jr_check_schedule_across_downtime(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (job_id,) = h.add(V1)
    h.run(0)
    assert h.run(60) == Result.CHECK_WAIT  # 1回目（次は 300）
    # 300 の照合の時刻に止まっていて、480 に動き出した
    h.restart(480)
    assert h.run(480) == Result.CHECK_WAIT  # 1回だけ照合（2回目）
    assert h.run(481) == Result.IDLE
    assert h.job(job_id).next_check_at == at(480 + 600)
    assert h.run(1079) == Result.IDLE
    assert h.run(1080) == Result.CHECK_WAIT  # 3回目
    assert h.run(1080 + 900) == Result.COMPLETED  # 4回目で決着（30分を過ぎても予定が残る）
    assert len(h.drive.find_calls) == 4 and len(h.drive.create_calls) == 2


def test_jr_check_unknown_search_not_counted(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (job_id,) = h.add(V1)
    h.run(0)
    h.drive.search_plan = [SearchResult(SearchResult.UNKNOWN)]
    assert h.run(60) == Result.CHECK_WAIT
    job = h.job(job_id)
    assert job.check_count == 0 and job.next_check_at == at(120)
    assert h.run(120) == Result.CHECK_WAIT
    assert h.job(job_id).check_count == 1


def test_jr_check_finds_two_picks_earliest(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (job_id,) = h.add(V1)
    h.run(0)
    h.drive.search_plan = [SearchResult(SearchResult.FOUND, (FoundFile("LATE", "2026-11-28T03:00:09+00:00"),
                                                            FoundFile("EARLY", "2026-11-28T03:00:01+00:00")))]
    assert h.run(60) == Result.COMPLETED
    job = h.job(job_id)
    assert job.document_id == "EARLY" and job.duplicate_ids == ["LATE"]


@pytest.mark.parametrize("saved_first", [True, False])
def test_jr_recreated_duplicate_recheck_keeps_saved_id(tmp_path, saved_first):
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (job_id,) = h.add(V1)
    h.run(0)
    for t in (60, 300, 900):
        h.run(t)
    assert h.run(1800) == Result.COMPLETED
    saved = h.job(job_id).document_id
    other = FoundFile("OTHER", "2026-11-28T02:00:00+00:00")
    mine = FoundFile(saved, "2026-11-28T03:30:00+00:00")
    files = (mine, other) if saved_first else (other, mine)
    h.drive.search_plan = [SearchResult(SearchResult.FOUND, files)]
    h.run(1800 + 1799)
    assert h.drive.search_plan  # まだ探し直さない
    h.run(1800 + 1800)
    job = h.job(job_id)
    assert job.document_id == saved and job.duplicate_ids == ["OTHER"]  # 保存済みのIDは変わらない
    assert job.document_url.endswith(f"/{saved}/edit")


def test_jr_recreate_allowed_then_crash_goes_straight_to_recreate(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost", Crash()]
    (job_id,) = h.add(V1)
    h.run(0)
    for t in (60, 300, 900):
        h.run(t)
    with pytest.raises(Crash):  # 4回目で「作り直してよい」を保存した直後（作成の前）に止まる
        h.run(1800)
    assert h.job(job_id).recreate_allowed
    finds = len(h.drive.find_calls)
    h.restart(1900)
    # 作成中のまま止まったので結果不明として扱い、照合の回数を0から数え直す（作り直しの要求が届いたかもしれないため）
    assert h.run(1900) == Result.CHECK_WAIT
    assert h.job(job_id).check_count == 0
    assert len(h.drive.find_calls) == finds


def test_jr_recreate_allowed_saved_then_stop_before_creating(tmp_path):
    """(B) 4回目で「作り直してよい」を保存した直後（作成中にする前）に止まる：照合をやり直さずに作り直す。"""
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (job_id,) = h.add(V1)
    h.run(0)
    for t in (60, 300, 900):
        h.run(t)
    h.store.claim_next(at(1800))
    h.store.record_creation_check(job_id, SearchResult(SearchResult.NOT_FOUND), at(1800))
    finds = len(h.drive.find_calls)
    h.restart(1900)
    assert h.run(1900) == Result.COMPLETED
    assert len(h.drive.find_calls) == finds and len(h.drive.create_calls) == 2


def test_jr_recreate_request_unknown_again_restarts_count(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost", "unknown_lost"]
    (job_id,) = h.add(V1)
    h.run(0)
    for t in (60, 300, 900):
        h.run(t)
    assert h.run(1800) == Result.CHECK_WAIT  # 作り直しの要求もまた結果不明
    job = h.job(job_id)
    assert job.check_count == 0 and job.next_check_at == at(1860)
    for t in (1860, 2100, 2700):
        assert h.run(t) == Result.CHECK_WAIT
    assert h.run(3600) == Result.COMPLETED
    assert len(h.drive.create_calls) == 3


# --- 中断の位置ごとの呼び出し回数（既知の限界） ---

def test_jr_crash_after_openai_response_before_save_calls_openai_again(tmp_path):
    h = Harness(tmp_path)
    original = h.store.save_summary

    def crash_before_save(*args, **kwargs):
        raise Crash()

    h.store.save_summary = crash_before_save
    (job_id,) = h.add(V1)
    with pytest.raises(Crash):
        h.run(0)
    assert h.summarizer.calls == 1
    h.restart(60)
    assert h.run(60) == Result.COMPLETED
    assert h.summarizer.calls == 2  # 設計の限界：もう1回呼ばれる
    assert len(h.drive.create_calls) == 1
    # 1回目の費用は合計に入らない（保存できていないため）
    assert h.store.status_snapshot(at(60)).cost_total_usd == pytest.approx(0.023)
    assert original  # 未使用警告よけ


def test_jr_crash_right_after_summary_saved_does_not_call_openai_again(tmp_path):
    h = Harness(tmp_path)
    original = h.store.save_summary

    def save_then_crash(*args, **kwargs):
        original(*args, **kwargs)
        raise Crash()

    h.store.save_summary = save_then_crash
    (job_id,) = h.add(V1)
    with pytest.raises(Crash):
        h.run(0)
    h.restart(60)
    assert h.run(60) == Result.COMPLETED
    assert h.summarizer.calls == 1 and len(h.drive.create_calls) == 1
    assert h.drive.find_calls == []


def test_jr_crash_while_creating_found_document_is_reused(tmp_path):
    h = Harness(tmp_path)

    def create_then_crash(draft, job_id):
        h.drive.create_calls.append(draft)
        h.drive.files.append({"id": "DOC1", "job_id": job_id, "created": h.drive.now, "visible": h.drive.now})
        raise Crash()

    h.drive.create_document = create_then_crash
    (job_id,) = h.add(V1)
    with pytest.raises(Crash):
        h.run(0)
    h.restart(30)
    assert h.run(30) == Result.CHECK_WAIT
    assert h.run(90) == Result.COMPLETED
    assert h.job(job_id).document_id == "DOC1"
    assert h.drive.docs_for(job_id) == ["DOC1"]  # ドキュメントを2つ作らない
    assert h.summarizer.calls == 1


# --- 想定外の例外 ---

def test_jr_unexpected_exception_does_not_stop_loop(tmp_path):
    h = Harness(tmp_path, summarizer=FakeSummarizer(RuntimeError("bug")))
    ids = h.add(V1, V2)
    result = h.run(0)
    assert result == Result.RETRY
    assert h.job(ids[0]).summary_failures == 1
    assert h.run(60) == Result.COMPLETED
    assert h.run(120) == Result.COMPLETED
    assert h.job(ids[0]).status == JobStatus.COMPLETED


# --- 順番係の間隔 ---

def test_jr_one_per_run_and_queue_added_during_processing(tmp_path):
    h = Harness(tmp_path)
    ids = h.add(V1, V2)
    assert h.run(0) == Result.COMPLETED
    ids += h.add(V3)  # 処理中にストックへ追加
    assert h.run(60) == Result.COMPLETED
    assert h.run(120) == Result.COMPLETED
    assert h.caption.calls == [V1, V2, V3]
    assert all(h.job(i).status == JobStatus.COMPLETED for i in ids)


# =========================================================
# レビュー（youtube:2）の指摘への回帰テスト
# =========================================================

def _until(h, job_id, stop, limit=500, start=0.0):
    """待つ必要のある時刻まで進めながら run を繰り返す。stop(result) が真になったら止める。
    何もしなかった回（一時停止中など）は、順番係と同じく1分進める。"""
    t, result = start, None
    for _ in range(limit):
        result = h.run(t)
        if stop(result):
            return t, result
        job = h.job(job_id)
        nb = job.not_before.timestamp() - T0.timestamp() if job.not_before else t
        t = max(t + (60 if result == Result.IDLE else 1), nb)
    raise AssertionError("終わりませんでした")


def test_jr_review_a1_slow_create_counts_from_response_time(tmp_path):
    """(A)1：作成の応答に90秒かかって 504 が返った。結果不明の時刻は応答の時刻で、30分を待たずに作り直さない。"""
    h = Harness(tmp_path)

    def slow_create(draft, job_id):
        h.drive.create_calls.append(draft)
        h.clock_now = at(90)  # 応答（504）が返ったのは 90秒後
        h.drive.files.append({"id": "DOC1", "job_id": job_id, "created": at(0), "visible": at(90 + 1800)})
        raise GoogleError(GoogleError.TRANSIENT, 504, None, creation_unknown=True)

    h.drive.create_document = slow_create
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.CHECK_WAIT
    job = h.job(job_id)
    assert job.unknown_since == at(90) and job.next_check_at == at(150)
    assert h.run(149) == Result.IDLE
    assert h.run(150) == Result.CHECK_WAIT
    assert h.run(390) == Result.CHECK_WAIT
    assert h.run(990) == Result.CHECK_WAIT
    assert h.run(1889) == Result.IDLE  # 古い数え方なら 1800 で作り直していた
    assert h.run(1890) == Result.COMPLETED
    assert len(h.drive.create_calls) == 1 and h.drive.docs_for(job_id) == ["DOC1"]


def test_jr_review_a1_slow_check_next_from_response_time(tmp_path):
    """(A)1：照合の応答に30秒かかったら、次の照合はその応答の時刻から数える。"""
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (job_id,) = h.add(V1)
    h.run(0)
    original = h.drive.find_document_by_job_id

    def slow_find(jid):
        h.clock_now = h.clock_now + timedelta(seconds=30)
        return original(jid)

    h.drive.find_document_by_job_id = slow_find
    h.run(60)
    assert h.job(job_id).next_check_at == at(60 + 30 + 240)


def test_jr_review_a2_probe_transient_keeps_pause(tmp_path):
    """(A)2：残高切れで止まり、30分後の確かめが一時的な 503 なら止めたまま。2本目の字幕は呼ばない。"""
    exhausted = SummaryOutcome(SummaryOutcome.EXHAUSTED, error_code="credit_balance_exhausted")
    transient = SummaryOutcome(SummaryOutcome.TRANSIENT, error_code="OPENAI_503")
    h = Harness(tmp_path, summarizer=FakeSummarizer(exhausted, transient))
    ids = h.add(V1, V2)
    assert h.run(0) == Result.PAUSED
    assert h.run(1800) == Result.TRANSIENT
    assert h.store.pause_state().paused  # 回復を確かめられていない
    for t in (1860, 1920, 2400, 3599):
        assert h.run(t) == Result.IDLE
    assert h.caption.calls == [V1]  # 2本目の字幕呼び出しは0回
    assert h.run(3600) == Result.COMPLETED  # 次の確かめで要約が成功 → 再開
    assert not h.store.pause_state().paused
    assert h.run(3660) == Result.COMPLETED
    assert h.caption.calls == [V1, V2]


def test_jr_review_a2_google_pause_probe_needs_google_success(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = [GoogleError(GoogleError.AUTH_EXPIRED, 400, "invalid_grant"),
                           GoogleError(GoogleError.TRANSIENT, 503)]
    ids = h.add(V1, V2)
    assert h.run(0) == Result.PAUSED
    assert h.run(1800) == Result.TRANSIENT
    assert h.store.pause_state().paused
    assert h.run(1900) == Result.IDLE and h.caption.calls == [V1]


def test_jr_review_a3_create_unknown_eight_times_pauses_then_checks_first(tmp_path):
    """(A)3：作成が毎回 503（結果不明）・照合は毎回「無い」。作成8回で一時停止し、再開は照合から。"""
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"] * 20
    (job_id,) = h.add(V1)
    t, result = _until(h, job_id, lambda r: r == Result.PAUSED)
    assert len(h.drive.create_calls) == 8
    pause = h.store.pause_state()
    assert pause.paused and pause.reason == PAUSE_REASON_GOOGLE_DOWN
    job = h.job(job_id)
    assert job.creation_state == CreationState.UNKNOWN and job.status == JobStatus.QUEUED
    finds = len(h.drive.find_calls)
    h.drive.create_plan = []  # Google が直った
    assert h.run(t + 1800) == Result.CHECK_WAIT  # 確かめ：作らずに照合から
    assert len(h.drive.find_calls) == finds + 1 and len(h.drive.create_calls) == 8
    # 検索が空なだけでは書き出し障害からの回復とみなさない（再レビュー(A)2）
    assert h.store.pause_state().paused
    t2, result = _until(h, job_id, lambda r: r == Result.COMPLETED, start=t + 1801)
    assert not h.store.pause_state().paused  # 作り直しに成功して再開
    assert len(h.drive.create_calls) == 9


def test_jr_review_a4_crash_after_thumbnail_resumes_at_finish_only(tmp_path):
    """(A)4：仕上げ（画像の挿入）の直後、完了の保存の前に止まる。再開は作成せず、同じ文書の仕上げからやり直す。
    同じ文書への画像の二重挿入は、GoogleDocsPublisher が文書の画像の有無を見て防ぐ（test_gp_finish_layout_twice_inserts_thumbnail_once）。"""
    h = Harness(tmp_path)
    original = h.drive.finish_layout

    def finish_then_crash(document_id, candidates):
        original(document_id, candidates)
        raise Crash()

    h.drive.finish_layout = finish_then_crash
    (job_id,) = h.add(V1)
    with pytest.raises(Crash):
        h.run(0)
    h.drive.finish_layout = original
    h.restart(30)
    assert h.run(30) == Result.COMPLETED
    assert len(h.drive.create_calls) == 1
    assert h.drive.finish_calls == ["DOC1", "DOC1"]


def test_jr_review_a5_failed_summary_costs_are_counted(tmp_path):
    """(A)5：使用量が返った要約の失敗（incomplete）2回の費用が、合計に入る。"""
    failed = SummaryOutcome(SummaryOutcome.FAILED, error_code="SUMMARY_INCOMPLETE", cost_usd=0.006,
                            usage={"input": 1000, "cached": 0, "cache_write": 0, "output": 1000})
    h = Harness(tmp_path, summarizer=FakeSummarizer(failed, failed))
    (job_id,) = h.add(V1)
    h.run(0)
    h.run(61)
    assert h.job(job_id).status == JobStatus.FAILED
    snap = h.store.status_snapshot(at(61))
    assert snap.cost_total_usd == pytest.approx(0.012) and snap.cost_today_usd == pytest.approx(0.012)


def test_jr_review_a5_failure_then_success_counted_once_each(tmp_path):
    failed = SummaryOutcome(SummaryOutcome.FAILED, error_code="SUMMARY_INCOMPLETE", cost_usd=0.006)
    h = Harness(tmp_path, summarizer=FakeSummarizer(failed))
    (job_id,) = h.add(V1)
    h.run(0)
    assert h.run(61) == Result.COMPLETED
    assert h.store.status_snapshot(at(61)).cost_total_usd == pytest.approx(0.006 + 0.023)


# =========================================================
# 再レビュー（youtube:2 の2回目）の指摘への回帰テスト
# =========================================================

def _pause_after_eight_unknown_creates(h, job_id, visible_after=None):
    """作成を毎回「結果不明」にして、8回目で一時停止させる。止まった時刻（秒）を返す。"""
    h.drive.create_plan = ["unknown_lost"] * 7 + ["unknown_created"]
    if visible_after is not None:
        h.drive.visible_after = visible_after
    t, result = _until(h, job_id, lambda r: r == Result.PAUSED)
    assert len(h.drive.create_calls) == 8
    return t


def test_jr_rereview_a1_restart_right_after_pause_keeps_check_schedule(tmp_path):
    """(A)1：8回目の結果不明で止まった1秒後に再起動しても、照合は予定（60秒後）より前に行わない。
    元の文書が30分後に検索に現れても、作り直さずにそれを使い、文書は1件だけ。"""
    h = Harness(tmp_path)
    (job_id,) = h.add(V1)
    t = _pause_after_eight_unknown_creates(h, job_id, visible_after=1800)
    job = h.job(job_id)
    assert job.next_check_at == at(t + 60) and job.not_before == at(t + 60)  # 止めても照合の予定を保つ
    finds = len(h.drive.find_calls)
    h.restart(t + 1)
    assert h.run(t + 1) == Result.IDLE  # 起動直後の確かめは、照合の予定まで持ち越す
    assert h.run(t + 59) == Result.IDLE
    assert len(h.drive.find_calls) == finds
    assert h.run(t + 60) == Result.CHECK_WAIT  # 予定の時刻に1回目の照合（まだ無い）
    assert h.store.pause_state().paused
    for s in (t + 300, t + 1799):
        assert h.run(s) == Result.IDLE  # 確かめは30分ごと
    assert h.run(t + 60 + 1800) == Result.COMPLETED  # 元の文書が見つかる → それを使って再開
    assert not h.store.pause_state().paused
    created = h.drive.files[-1]["id"]
    assert h.job(job_id).document_id == created
    assert len(h.drive.create_calls) == 8 and h.drive.docs_for(job_id) == [created]


def test_jr_rereview_a1_not_due_check_is_not_searched(tmp_path):
    """(A)1：照合の予定前に順番が回ってきても検索しない（4回の照合に数えない）。"""
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (job_id,) = h.add(V1)
    h.run(0)  # 結果不明。照合の予定は60秒後
    # 予定前（10秒後）に、何かの理由でこの1本の書き出しへ進んだ場合
    assert h.runner._write_document(h.store.get_job(job_id), at(10)) == Result.CHECK_WAIT
    assert h.drive.find_calls == [] and h.job(job_id).check_count == 0
    assert h.job(job_id).not_before == at(60)


def test_jr_rereview_a2_search_only_does_not_resume_write_outage(tmp_path):
    """(A)2：作成は 503 のまま、検索は「無い」。停止後の検索だけでは再開せず、2本目の字幕は呼ばない。"""
    h = Harness(tmp_path)
    ids = h.add(V1, V2)
    h.drive.create_plan = ["unknown_lost"] * 40
    t, _ = _until(h, ids[0], lambda r: r == Result.PAUSED)
    probe_t = t + 1800
    assert h.run(probe_t) == Result.CHECK_WAIT  # 確かめの検索は「無い」
    assert h.store.pause_state().paused
    for s in (probe_t + 60, probe_t + 600, probe_t + 1799):
        assert h.run(s) == Result.IDLE
    assert h.caption.calls == [V1]  # 2本目の字幕は0回


def test_jr_rereview_a3_mixed_create_errors_pause_at_eight(tmp_path):
    """(A)3：作成が 429 を7回、そのあと 503 を返す。種類が混ざっても8回目で一時停止する。"""
    h = Harness(tmp_path)
    h.drive.create_plan = [GoogleError(GoogleError.TRANSIENT, 429)] * 7 + ["unknown_lost"]
    (job_id,) = h.add(V1)
    t, result = _until(h, job_id, lambda r: r == Result.PAUSED)
    assert len(h.drive.create_calls) == 8
    assert h.store.pause_state().reason == PAUSE_REASON_GOOGLE_DOWN
    job = h.job(job_id)
    assert job.creation_state == CreationState.UNKNOWN and job.check_count == 0  # 照合の進捗は別に持つ


def test_jr_rereview_a3_unknown_then_transient_also_counts(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"] + [GoogleError(GoogleError.TRANSIENT, 429)] * 7
    (job_id,) = h.add(V1)
    t, result = _until(h, job_id, lambda r: r == Result.PAUSED)
    assert len(h.drive.create_calls) == 8


# =========================================================
# 再レビュー（youtube:2 の3回目）の指摘への回帰テスト
# =========================================================

def _crash_after(h, name):
    """JobStore の name を、本来の保存をしたあとにプロセスが止まるものに差し替える。"""
    original = getattr(h.store, name)

    def wrapped(*args, **kwargs):
        result = original(*args, **kwargs)
        raise Crash()

    setattr(h.store, name, wrapped)


def _pause_with_eight_429(h, job_id, retry_after=None):
    h.drive.create_plan = [GoogleError(GoogleError.TRANSIENT, 429, retry_after=retry_after)] * 8
    t, result = _until(h, job_id, lambda r: r == Result.PAUSED)
    assert len(h.drive.create_calls) == 8
    return t


def test_jr_rereview3_a1_crash_after_recovery_document_saved(tmp_path):
    """(A)1：停止後の確かめで作成に成功し、文書IDを保存した直後に止まる。再起動後、停止は解けていて、仕上げは1回で完了する。"""
    h = Harness(tmp_path)
    (job_id,) = h.add(V1)
    t = _pause_with_eight_429(h, job_id)
    _crash_after(h, "record_creation_outcome")
    with pytest.raises(Crash):
        h.run(t + 1800)
    assert not JobStore(h.path).pause_state().paused  # 文書IDの保存と同じ書き込みで再開済み
    h.restart(t + 1801)
    assert h.run(t + 1801) == Result.COMPLETED
    assert h.drive.finish_calls == ["DOC1"] and len(h.drive.create_calls) == 9
    assert not h.store.pause_state().paused


def test_jr_rereview3_a1_openai_crash_after_recovery_summary_saved(tmp_path):
    """(A)1 と同じ原因：残高切れの確かめで要約を保存した直後に止まっても、再起動後に停止は残らない。"""
    exhausted = SummaryOutcome(SummaryOutcome.EXHAUSTED, error_code="credit_balance_exhausted")
    h = Harness(tmp_path, summarizer=FakeSummarizer(exhausted))
    ids = h.add(V1, V2)
    assert h.run(0) == Result.PAUSED
    _crash_after(h, "save_summary")
    with pytest.raises(Crash):
        h.run(1800)
    h.restart(1801)
    assert not h.store.pause_state().paused
    assert h.run(1801) == Result.COMPLETED
    assert h.run(1861) == Result.COMPLETED and h.summarizer.calls == 3


def test_jr_rereview3_a2_crash_after_eighth_failure_saved_keeps_pause(tmp_path):
    """(A)2：429 を7回のあと結果不明。8回目の保存の直後（停止の前）に止まっても、停止は失われない。"""
    h = Harness(tmp_path)
    ids = h.add(V1, V2)
    h.drive.create_plan = [GoogleError(GoogleError.TRANSIENT, 429)] * 7 + ["unknown_lost"]
    t, _ = _until(h, ids[0], lambda r: len(h.drive.create_calls) == 7 and r == Result.TRANSIENT)
    _crash_after(h, "record_creation_outcome")
    job = h.job(ids[0])
    t = job.not_before.timestamp() - T0.timestamp()
    with pytest.raises(Crash):
        h.run(t)
    h.restart(t + 1)
    pause = h.store.pause_state()
    assert pause.paused and pause.reason == PAUSE_REASON_GOOGLE_DOWN
    for s in (t + 1, t + 61, t + 600, t + 1799):
        h.run(s)
    assert h.caption.calls == [V1]  # 2本目の字幕は0回
    assert h.drive.docs_for(ids[1]) == []


def test_jr_rereview3_a3_permanent_error_resets_transient_streak(tmp_path):
    """(A)3：429×7 → 400 → 429。最後の 429 は新しい連続の1回目で、一時停止しない。"""
    h = Harness(tmp_path)
    h.drive.create_plan = ([GoogleError(GoogleError.TRANSIENT, 429)] * 7
                           + [GoogleError(GoogleError.PERMANENT, 400, "badRequest")]
                           + [GoogleError(GoogleError.TRANSIENT, 429)])
    (job_id,) = h.add(V1)
    results = []
    t = 0.0
    while len(h.drive.create_calls) < 9:
        results.append(h.run(t))
        job = h.job(job_id)
        t = max(t + 60, job.not_before.timestamp() - T0.timestamp() if job.not_before else t)
    assert Result.PAUSED not in results
    assert not h.store.pause_state().paused
    job = h.job(job_id)
    assert job.create_failures == 1 and job.status == JobStatus.RETRY_WAIT
    assert h.run(t + 1800) == Result.COMPLETED  # 次は成功


def test_jr_rereview3_a4_retry_after_kept_on_eighth_429(tmp_path):
    """(A)4：8回目の 429 が Retry-After 3600。一時停止しても、再起動しても、3600秒より前に作成しない。"""
    h = Harness(tmp_path)
    (job_id,) = h.add(V1)
    h.drive.create_plan = [GoogleError(GoogleError.TRANSIENT, 429)] * 7 + [
        GoogleError(GoogleError.TRANSIENT, 429, retry_after=3600)]
    t, _ = _until(h, job_id, lambda r: r == Result.PAUSED)
    assert h.job(job_id).not_before == at(t + 3600)
    for s in (t + 1800, t + 1801, t + 3000):
        assert h.run(s) == Result.IDLE
    h.restart(t + 3100)  # 起動直後の確かめでも繰り上げない
    assert h.run(t + 3100) == Result.IDLE
    assert h.run(t + 3599) == Result.IDLE
    assert len(h.drive.create_calls) == 8
    assert h.run(t + 3600) == Result.COMPLETED
    assert len(h.drive.create_calls) == 9 and not h.store.pause_state().paused


# =========================================================
# 再レビュー（youtube:2 の4回目）の指摘への回帰テスト
# =========================================================

def test_jr_rereview4_a1_crash_after_complete_on_auth_recovery(tmp_path):
    """(A)1：仕上げで許可切れ → 確かめで仕上げが成功し、完了を保存した直後に止まる。再起動後は「動作中」。"""
    h = Harness(tmp_path)
    h.drive.finish_plan = [GoogleError(GoogleError.AUTH_EXPIRED, 400, "invalid_grant")]
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.PAUSED
    assert h.store.pause_state().reason == PAUSE_REASON_GOOGLE_AUTH
    _crash_after(h, "complete")
    with pytest.raises(Crash):
        h.run(1800)
    h.restart(1801)
    assert h.job(job_id).status == JobStatus.COMPLETED
    assert not h.store.pause_state().paused  # 待ちが0本でも、停止が残らない
    assert len(h.drive.create_calls) == 1


def test_jr_rereview4_a2_unknown_503_retry_after_delays_recreation(tmp_path):
    """(A)2：429×7 のあと、Retry-After 14400 付きの 503（結果不明）。照合4回が済んでも、4時間たつまで作り直さない。"""
    h = Harness(tmp_path)
    (job_id,) = h.add(V1)
    h.drive.create_plan = [GoogleError(GoogleError.TRANSIENT, 429)] * 7 + [
        GoogleError(GoogleError.TRANSIENT, 503, retry_after=14400, creation_unknown=True)]
    create_times = []
    original = h.drive.create_document

    def timed_create(draft, jid):
        create_times.append(h.drive.now)
        return original(draft, jid)

    h.drive.create_document = timed_create
    t, _ = _until(h, job_id, lambda r: r == Result.PAUSED)
    unknown_at = create_times[-1]
    assert len(create_times) == 8
    _until(h, job_id, lambda r: r == Result.COMPLETED, start=t + 60, limit=2000)
    assert len(h.drive.find_calls) >= 4
    assert len(create_times) == 9
    assert create_times[8] >= unknown_at + timedelta(seconds=14400)


def test_jr_rereview4_a2_unknown_without_retry_after_unchanged(tmp_path):
    """Retry-After の無い結果不明は、これまでどおり4回の照合のあと（30分後）に作り直す。"""
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (job_id,) = h.add(V1)
    h.run(0)
    for s in (60, 300, 900):
        h.run(s)
    assert h.run(1800) == Result.COMPLETED and len(h.drive.create_calls) == 2


# =========================================================
# 再レビュー（youtube:2 の5回目）の指摘への回帰テスト
# =========================================================

def test_jr_rereview5_a1_auth_expiry_during_write_outage_keeps_outage(tmp_path):
    """(A)1：書き出し障害で止まったあと、照合で許可切れ。許可が直っても、文書を確保するまでは止めたまま。"""
    h = Harness(tmp_path)
    ids = h.add(V1, V2)
    h.drive.create_plan = [GoogleError(GoogleError.TRANSIENT, 429)] * 7 + ["unknown_lost"]
    t, _ = _until(h, ids[0], lambda r: r == Result.PAUSED)
    assert h.store.pause_state().reason == PAUSE_REASON_GOOGLE_DOWN
    h.drive.search_plan = [GoogleError(GoogleError.AUTH_EXPIRED, 400, "invalid_grant")]
    assert h.run(t + 1800) == Result.PAUSED
    pause = h.store.pause_state()
    assert pause.reason == PAUSE_REASON_GOOGLE_AUTH and pause.write_outage  # 書き出し障害は消えない
    h.restart(t + 1900)  # 許可を取り直して再起動
    assert h.run(t + 1900) == Result.CHECK_WAIT  # 検索は「無い」→ 許可は直った
    pause = h.store.pause_state()
    assert pause.paused and pause.reason == PAUSE_REASON_GOOGLE_DOWN  # 書き出し障害の停止に戻る
    for s in (t + 1960, t + 2500, t + 3699):
        h.run(s)
    assert h.caption.calls == [V1]  # 2本目の字幕は0回
    _until(h, ids[0], lambda r: r == Result.COMPLETED, start=t + 3700, limit=2000)
    assert not h.store.pause_state().paused  # 作り直しに成功して再開
    assert h.run(t + 20000) == Result.COMPLETED and h.caption.calls == [V1, V2]


def test_jr_rereview5_a2_http_date_retry_after_delays_recreation(tmp_path):
    """(A)2：503 の Retry-After が HTTP 日時（4時間後）。4時間たつまで、作成は最初の1回だけ。"""
    from email.utils import format_datetime
    from docs_worker.models import parse_retry_after
    h = Harness(tmp_path)
    (job_id,) = h.add(V1)
    header = format_datetime(at(4 * 3600), usegmt=True)
    h.drive.create_plan = [GoogleError(GoogleError.TRANSIENT, 503, creation_unknown=True,
                                       retry_after=parse_retry_after(header, now=at(0)))]
    assert h.run(0) == Result.CHECK_WAIT
    for s in (60, 300, 900, 1800, 3600, 14399):
        h.run(s)
    assert len(h.drive.create_calls) == 1
    assert h.run(14400) == Result.COMPLETED and len(h.drive.create_calls) == 2


# =========================================================
# 再レビュー（youtube:2 の6回目）の指摘への回帰テスト
# =========================================================

def test_jr_rereview6_check_429_retry_after_is_kept(tmp_path):
    """(A)：60秒後の初回照合が 429・Retry-After 3600。最初の 429 から3600秒未満の照合は0回。"""
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.CHECK_WAIT
    h.drive.search_plan = [SearchResult(SearchResult.UNKNOWN, retry_after=3600)]
    assert h.run(60) == Result.CHECK_WAIT
    finds = len(h.drive.find_calls)
    job = h.job(job_id)
    assert job.check_count == 0 and job.next_check_at == at(3660)
    for s in (120, 600, 1800, 3659):
        assert h.run(s) == Result.IDLE
    assert len(h.drive.find_calls) == finds
    h.restart(3000)  # 再起動しても繰り上げない
    assert h.run(3000) == Result.IDLE and len(h.drive.find_calls) == finds
    assert h.run(3660) == Result.CHECK_WAIT and len(h.drive.find_calls) == finds + 1


def test_jr_rereview6_duplicate_recheck_retry_after_is_kept(tmp_path):
    """完了後の重複の探し直しでも、429 の Retry-After を守る。"""
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (job_id,) = h.add(V1)
    h.run(0)
    for s in (60, 300, 900):
        h.run(s)
    assert h.run(1800) == Result.COMPLETED
    h.drive.search_plan = [SearchResult(SearchResult.UNKNOWN, retry_after=7200)]
    h.run(3600)  # 完了の30分後の探し直し → 429
    assert h.job(job_id).duplicate_check_at == at(3600 + 7200)


# =========================================================
# 再レビュー（youtube:2 の7回目）の指摘への回帰テスト
# =========================================================

def test_jr_rereview7_duplicate_recheck_counts_from_response_time(tmp_path):
    """(A)：完了後の探し直しで、検索開始から30秒後に 429・Retry-After 3600。再起動を挟んでも、429 から3600秒未満は再検索しない。"""
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (job_id,) = h.add(V1)
    h.run(0)
    for s in (60, 300, 900):
        h.run(s)
    assert h.run(1800) == Result.COMPLETED
    original = h.drive.find_document_by_job_id

    def slow_429(jid):
        h.drive.find_calls.append(h.drive.now)
        h.clock_now = h.clock_now + timedelta(seconds=30)  # 応答（429）は30秒後
        return SearchResult(SearchResult.UNKNOWN, retry_after=3600)

    h.drive.find_document_by_job_id = slow_429
    h.run(3600)  # 完了の30分後の探し直し → 3630 に 429
    assert h.job(job_id).duplicate_check_at == at(3630 + 3600)
    finds = len(h.drive.find_calls)
    h.drive.find_document_by_job_id = original
    h.restart(5000)
    for s in (5000, 7199, 7229):
        h.run(s)
    assert len(h.drive.find_calls) == finds  # 429 から3600秒未満の再検索は0回
    h.run(7230)
    assert len(h.drive.find_calls) == finds + 1


# =========================================================
# 再レビュー（youtube:2 の8回目）の指摘への回帰テスト
# 外部 API の応答で待ち時間を決める箇所は、すべて応答を受けた時刻から数える
# =========================================================

class SlowCaption(FakeCaption):
    """応答に seconds 秒かかる字幕 API。"""

    def __init__(self, h, seconds, *plan):
        super().__init__(*plan)
        self.h, self.seconds = h, seconds

    def fetch(self, video_id):
        result = super().fetch(video_id)
        self.h.clock_now = self.h.clock_now + timedelta(seconds=self.seconds)
        return result


def _slow_caption_harness(tmp_path, *plan):
    h = Harness(tmp_path)
    h.caption = SlowCaption(h, 30, *plan)
    h.runner = h._runner()
    return h


def test_jr_rereview8_client_rate_limited_counts_from_response(tmp_path):
    """(A)：呼び出しから30秒後に retry_after 59。再試行は開始から89秒後で、再起動を挟んでもそれより前は0回。"""
    h = _slow_caption_harness(tmp_path, CaptionResult(CaptionResult.WAIT, retry_after=59,
                                                      error_code="CLIENT_RATE_LIMITED"))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.DEFERRED
    assert h.job(job_id).not_before == at(89)
    h.restart(61)
    assert h.run(61) == Result.IDLE and h.run(88) == Result.IDLE
    assert len(h.caption.calls) == 1
    assert h.run(89) == Result.COMPLETED and len(h.caption.calls) == 2


def test_jr_rereview8_caption_transient_wait_counts_from_response(tmp_path):
    h = _slow_caption_harness(tmp_path, CaptionResult(CaptionResult.TRANSIENT, error_code="CAPTION_API_NETWORK"))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.TRANSIENT
    assert h.job(job_id).not_before == at(30 + 60)


def test_jr_rereview8_caption_failure_retry_gap_counts_from_response(tmp_path):
    h = _slow_caption_harness(tmp_path, CaptionResult(CaptionResult.FAILED, error_code="RATE_LIMITED"))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.RETRY
    assert h.job(job_id).not_before == at(30 + 60)


def test_jr_rereview8_unexpected_error_retry_counts_from_now(tmp_path):
    """想定外の例外の記録も、例外が起きた時刻（応答のあと）からやり直しの1分を数える。"""
    h = Harness(tmp_path)

    def slow_then_bug(caption):
        h.summarizer.calls += 1
        h.clock_now = h.clock_now + timedelta(seconds=45)
        raise RuntimeError("bug")

    h.summarizer.summarize = slow_then_bug
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.RETRY
    assert h.job(job_id).not_before == at(45 + 60)


def test_jr_rereview8_caption_pacing_from_request_start(tmp_path):
    """1分の間隔は、api と同じく要求を出した時刻から数える（応答の遅さで間隔を延ばさない）。"""
    ticks = iter([100.0, 100.0])
    h = Harness(tmp_path)
    h.runner = JobRunner(h.store, h.caption, h.summarizer, h.drive, 155.0, clock=lambda: h.clock_now,
                         monotonic=lambda: next(ticks))
    h.add(V1)
    h.run(0)
    assert h.runner._last_caption_call == 100.0


# =========================================================
# 再レビュー（youtube:2 の9回目）の指摘への回帰テスト
# =========================================================

def test_jr_rereview9_a1_summary_limit_keeps_retry_after(tmp_path):
    """(A)1：OpenAI の一時的な失敗が8回続き、8回目が Retry-After 3600。失敗1回に変わっても、再起動を挟んでも3600秒は待つ。"""
    plan = [SummaryOutcome(SummaryOutcome.TRANSIENT, error_code="OPENAI_429", retry_after=1)] * 7 + [
        SummaryOutcome(SummaryOutcome.TRANSIENT, error_code="OPENAI_429", retry_after=3600)]
    h = Harness(tmp_path, summarizer=FakeSummarizer(*plan))
    (job_id,) = h.add(V1)
    t = 0.0
    for _ in range(7):
        assert h.run(t) == Result.TRANSIENT
        t += 60
    assert h.run(t) == Result.RETRY  # 8回目：要約の失敗1回
    job = h.job(job_id)
    assert job.summary_failures == 1 and job.not_before == at(t + 3600)
    calls = h.summarizer.calls
    h.restart(t + 60)
    for s in (t + 60, t + 1800, t + 3599):
        assert h.run(s) == Result.IDLE
    assert h.summarizer.calls == calls
    assert h.run(t + 3600) == Result.COMPLETED


def test_jr_rereview9_a1_short_retry_after_still_waits_retry_gap(tmp_path):
    """Retry-After がやり直しの1分より短いときは、1分のほうを守る（遅い方）。"""
    plan = [SummaryOutcome(SummaryOutcome.TRANSIENT, error_code="OPENAI_429", retry_after=1)] * 8
    h = Harness(tmp_path, summarizer=FakeSummarizer(*plan))
    (job_id,) = h.add(V1)
    t = 0.0
    for _ in range(7):
        h.run(t)
        t += 60
    assert h.run(t) == Result.RETRY
    assert h.job(job_id).not_before == at(t + 60)


def test_jr_rereview9_a2_restart_keeps_caption_interval(tmp_path):
    """(A)2：1本目の字幕取得から10秒後に worker を再起動しても、2本目の字幕は1本目から60秒たつまで呼ばない。"""
    h = Harness(tmp_path)
    ids = h.add(V1, V2)
    assert h.run(0) == Result.COMPLETED  # 1本目の字幕は 0秒
    h.restart(10)
    assert h.run(10) == Result.DEFERRED  # 起動直後でも呼ばない（失敗に数えない）
    assert h.caption.calls == [V1]
    assert h.job(ids[1]).caption_failures == 0 and h.job(ids[1]).not_before == at(60)
    assert h.run(59) == Result.IDLE
    assert h.run(60) == Result.COMPLETED and h.caption.calls == [V1, V2]


def test_jr_rereview9_a2_crash_during_caption_call_keeps_interval(tmp_path):
    """字幕の応答を待つ間に止まっても、呼び出しの前に残した時刻で間隔を守る。"""
    h = Harness(tmp_path, caption=FakeCaption(Crash()))
    original = h.caption.fetch

    def fetch(video_id):
        h.caption.calls.append(video_id)
        item = h.caption.plan.pop(0) if h.caption.plan else OK_CAPTION
        if isinstance(item, BaseException):
            raise item
        return item

    h.caption.fetch = fetch
    (job_id,) = h.add(V1)
    with pytest.raises(Crash):
        h.run(0)
    h.restart(5)
    assert h.run(5) == Result.DEFERRED and len(h.caption.calls) == 1
    assert h.run(60) == Result.COMPLETED and len(h.caption.calls) == 2


def test_jr_rereview9_a2_rate_limited_call_uses_api_retry_after(tmp_path):
    """api に断られた呼び出しは api の1分に数えられないので、次に呼んでよい時刻は api の retry_after に合わせる。"""
    h = Harness(tmp_path, caption=FakeCaption(CaptionResult(CaptionResult.WAIT, retry_after=20,
                                                            error_code="CLIENT_RATE_LIMITED")))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.DEFERRED
    assert h.store.caption_next_allowed_at() == at(20)
    assert h.run(20) == Result.COMPLETED


# =========================================================
# 再レビュー（youtube:2 の10回目）の指摘への回帰テスト
# 「保存を1回のまとまりにする」「使う直前に時計を取り直す」
# =========================================================

def test_jr_rereview10_a1_summary_limit_recorded_in_one_write(tmp_path):
    """(A)1：8回目の一時エラー（Retry-After 3600）の記録の直後に止まっても、失敗回数1回と3600秒の待ちが残る。"""
    plan = [SummaryOutcome(SummaryOutcome.TRANSIENT, error_code="OPENAI_429", retry_after=1)] * 7 + [
        SummaryOutcome(SummaryOutcome.TRANSIENT, error_code="OPENAI_429", retry_after=3600)]
    h = Harness(tmp_path, summarizer=FakeSummarizer(*plan))
    (job_id,) = h.add(V1)
    t = 0.0
    for _ in range(7):
        assert h.run(t) == Result.TRANSIENT
        t += 60
    _crash_after(h, "record_summary_failure")
    with pytest.raises(Crash):
        h.run(t)
    h.restart(t + 1)
    job = h.job(job_id)
    assert job.summary_failures == 1 and job.not_before == at(t + 3600)
    calls = h.summarizer.calls
    for s in (t + 1, t + 60, t + 3599):
        assert h.run(s) == Result.IDLE
    assert h.summarizer.calls == calls


def test_jr_rereview10_a2_caption_interval_uses_time_just_before_call(tmp_path):
    """(A)2：同じ周回の先頭の重複確認に30秒かかっても、次に字幕を呼んでよい時刻は字幕を呼んだ時刻＋60秒。"""
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (first,) = h.add(V1)
    h.run(0)
    for s in (60, 300, 900):
        h.run(s)
    assert h.run(1800) == Result.COMPLETED  # 作り直した1本。3600 に重複の探し直しがある
    (second,) = h.add(V2)
    original = h.drive.find_document_by_job_id

    def slow_find(jid):
        h.clock_now = h.clock_now + timedelta(seconds=30)
        return original(jid)

    h.drive.find_document_by_job_id = slow_find
    assert h.run(3600) == Result.COMPLETED  # 重複確認（30秒）→ 3630 に2本目の字幕
    assert h.store.caption_next_allowed_at() == at(3630 + 60)
    h.drive.find_document_by_job_id = original
    (third,) = h.add(V3)
    h.restart(3661)
    assert h.run(3661) == Result.DEFERRED  # 前回の字幕から31秒：呼ばない
    assert h.caption.calls == [V1, V2]
    assert h.run(3690) == Result.COMPLETED and h.caption.calls == [V1, V2, V3]


def test_jr_rereview10_create_rejected_recorded_in_one_write(tmp_path):
    """洗い出し：作成が 429（Retry-After 600）で断られ、その記録の直後に止まっても、600秒の待ちが残る。"""
    h = Harness(tmp_path)
    h.drive.create_plan = [GoogleError(GoogleError.TRANSIENT, 429, retry_after=600)]
    (job_id,) = h.add(V1)
    _crash_after(h, "record_create_rejected")
    with pytest.raises(Crash):
        h.run(0)
    h.restart(1)
    job = h.job(job_id)
    assert job.creation_state == CreationState.REJECTED and job.not_before == at(600)
    for s in (1, 60, 599):
        assert h.run(s) == Result.IDLE
    assert len(h.drive.create_calls) == 1
    assert h.run(600) == Result.COMPLETED


def test_jr_rereview10_create_auth_expired_pause_in_one_write(tmp_path):
    h = Harness(tmp_path)
    h.drive.create_plan = [GoogleError(GoogleError.AUTH_EXPIRED, 400, "invalid_grant")]
    ids = h.add(V1, V2)
    _crash_after(h, "record_create_rejected")
    with pytest.raises(Crash):
        h.run(0)
    h.restart(1)
    assert h.store.pause_state().reason == PAUSE_REASON_GOOGLE_AUTH
    h.run(60)
    assert h.caption.calls == [V1]


def test_jr_rereview10_caption_rate_limited_recorded_in_one_write(tmp_path):
    h = Harness(tmp_path, caption=FakeCaption(CaptionResult(CaptionResult.WAIT, retry_after=40,
                                                            error_code="CLIENT_RATE_LIMITED")))
    (job_id,) = h.add(V1)
    _crash_after(h, "defer_caption_rate_limited")
    with pytest.raises(Crash):
        h.run(0)
    assert h.store.caption_next_allowed_at() == at(40)
    assert JobStore(h.path).get_job(job_id).not_before == at(40)


def test_jr_rereview10_summary_exhausted_cost_and_pause_in_one_write(tmp_path):
    exhausted = SummaryOutcome(SummaryOutcome.EXHAUSTED, error_code="credit_balance_exhausted", cost_usd=0.001)
    h = Harness(tmp_path, summarizer=FakeSummarizer(exhausted))
    ids = h.add(V1, V2)
    _crash_after(h, "record_summary_failure")
    with pytest.raises(Crash):
        h.run(0)
    h.restart(1)
    assert h.store.pause_state().reason == PAUSE_REASON_OPENAI
    assert h.store.status_snapshot(at(1)).cost_total_usd == pytest.approx(0.001)
    h.run(60)
    assert h.caption.calls == [V1]


def test_jr_rereview10_unexpected_make_failure_document_deferred_in_one_write(tmp_path):
    h = Harness(tmp_path, summarizer=FakeSummarizer(RuntimeError("bug"), RuntimeError("bug")))
    (job_id,) = h.add(V1)
    assert h.run(0) == Result.RETRY
    _crash_after(h, "record_failure")
    with pytest.raises(Crash):
        h.run(61)
    job = JobStore(h.path).get_job(job_id)
    assert job.doc_kind == DocKind.SUMMARY_FAILED
    assert job.status != JobStatus.PROCESSING and job.not_before == at(121)


def test_jr_rereview10_creating_found_at_start_uses_fresh_time(tmp_path):
    """洗い出し：周回の先頭の重複確認に30秒かかったあと、「作成中」で止まっていた1本を結果不明にする時刻は、いまの時刻。"""
    h = Harness(tmp_path)
    h.drive.create_plan = ["unknown_lost"]
    (first,) = h.add(V1)
    h.run(0)
    for s in (60, 300, 900):
        h.run(s)
    assert h.run(1800) == Result.COMPLETED
    (second,) = h.add(V2)
    h.drive.create_plan = [Crash()]
    with pytest.raises(Crash):
        h.run(1900)  # 2本目：作成中で止まる
    h.restart(3600)
    original = h.drive.find_document_by_job_id

    def slow_find(jid):
        h.clock_now = h.clock_now + timedelta(seconds=30)
        return original(jid)

    h.drive.find_document_by_job_id = slow_find
    assert h.run(3600) == Result.CHECK_WAIT
    job = h.job(second)
    assert job.unknown_since == at(3630) and job.next_check_at == at(3690)


# =========================================================
# 再レビュー（youtube:2 の11回目）の指摘への回帰テスト
# =========================================================

def _slow_reservation(h, seconds):
    """字幕 API の予約の書き込みが、最初の1回だけ seconds 秒待たされる。"""
    original = h.store.set_caption_next_allowed_at
    state = {"slow": True}

    def slow(when):
        if state["slow"]:
            state["slow"] = False
            h.clock_now = h.clock_now + timedelta(seconds=seconds)
        return original(when)

    h.store.set_caption_next_allowed_at = slow


def test_jr_rereview11_a1_slow_reservation_write_rewrites_reservation(tmp_path):
    """(A)1：予約の書き込みが15秒待たされても、残る予約は実際に呼んだ時刻（15秒）＋60秒。再起動後も60秒未満では呼ばない。"""
    h = Harness(tmp_path)
    ids = h.add(V1, V2)
    _slow_reservation(h, 15)
    call_times = []
    original_fetch = h.caption.fetch
    h.caption.fetch = lambda vid: (call_times.append(h.clock_now), original_fetch(vid))[1]
    assert h.run(0) == Result.COMPLETED
    assert call_times == [at(15)]
    reservation = h.store.caption_next_allowed_at()
    # 予約は実際に呼んだ時刻（15秒）＋60秒以降。書き込みが遅かった分だけ余裕を延ばすので、少し後ろになる
    assert reservation >= at(75)
    h.restart(61)
    assert h.run(61) == Result.DEFERRED and h.run(74) == Result.IDLE
    assert len(call_times) == 1
    r = (reservation - T0).total_seconds()
    assert h.run(r) == Result.COMPLETED and call_times[1] == reservation
    assert (call_times[1] - call_times[0]).total_seconds() >= 60


@pytest.mark.parametrize("write_seconds,expected_call,expected_reservation", [
    (0.5, 0.5, 61),     # 余裕（1秒）の中で書けた：予約は「書く前の時刻＋61秒」で、呼ぶ時刻から60秒以上あく
    (15, 15, 15 + 60 + 30),  # 余裕を超えた：取り直した時刻で、書き込みの時間に合わせて延ばした余裕（15×2）で書き直す
])
def test_jr_rereview11_a1_margin_in_production_setting(tmp_path, write_seconds, expected_call, expected_reservation):
    h = Harness(tmp_path)
    h.runner = JobRunner(h.store, h.caption, h.summarizer, h.drive, 155.0, clock=lambda: h.clock_now,
                         monotonic=lambda: (h.clock_now - T0).total_seconds(),
                         caption_margin_seconds=1.0)
    h.add(V1)
    _slow_reservation(h, write_seconds)
    call_times = []
    original_fetch = h.caption.fetch
    h.caption.fetch = lambda vid: (call_times.append(h.clock_now), original_fetch(vid))[1]
    h.run(0)
    assert call_times == [at(expected_call)]
    reservation = h.store.caption_next_allowed_at()
    assert reservation == at(expected_reservation)
    assert (reservation - call_times[0]).total_seconds() >= 60


# =========================================================
# 再レビュー（youtube:2 の12回目）の指摘への回帰テスト
# =========================================================

def test_jr_rereview12_a1_slow_reservation_every_time_defers_and_moves_on(tmp_path):
    """(A)1：予約の書き込みがどんどん遅くなる（2・5・11秒）。延ばした余裕にも収まらないので、書き直しは上限で止め、
    字幕を呼ばずに後回しにして次の周回へ進む。（毎回同じくらい遅いだけなら進む：rereview13 のテスト）"""
    h = Harness(tmp_path)
    h.runner = JobRunner(h.store, h.caption, h.summarizer, h.drive, 155.0, clock=lambda: h.clock_now,
                         monotonic=lambda: (h.clock_now - T0).total_seconds(),
                         caption_margin_seconds=1.0)
    ids = h.add(V1, V2)
    writes = []
    original = h.store.set_caption_next_allowed_at

    delays = iter([2, 5, 11])

    def slow(when):
        writes.append(when)
        h.clock_now = h.clock_now + timedelta(seconds=next(delays))
        return original(when)

    h.store.set_caption_next_allowed_at = slow
    assert h.run(0) == Result.DEFERRED
    assert len(writes) == 3 and h.caption.calls == []
    job = h.job(ids[0])
    assert job.caption_failures == 0 and job.status == JobStatus.QUEUED
    assert job.not_before == writes[-1]  # 最後に書いた予約まで後回し
    h.store.set_caption_next_allowed_at = original
    h.run(200)  # 書き込みが直れば、次の周回で進む
    assert h.caption.calls == [V1]


def test_jr_rereview12_a1_stop_request_ends_rewrite_loop(tmp_path):
    h = Harness(tmp_path)
    h.runner = JobRunner(h.store, h.caption, h.summarizer, h.drive, 155.0, clock=lambda: h.clock_now,
                         monotonic=lambda: (h.clock_now - T0).total_seconds(),
                         caption_margin_seconds=1.0)
    (job_id,) = h.add(V1)
    writes = []
    original = h.store.set_caption_next_allowed_at

    def slow(when):
        writes.append(when)
        h.clock_now = h.clock_now + timedelta(seconds=2)
        if len(writes) == 1:
            h.runner.stop()  # 1回目の書き込み中に停止の要求
        return original(when)

    h.store.set_caption_next_allowed_at = slow
    assert h.run(0) == Result.DEFERRED
    assert len(writes) == 1 and h.caption.calls == []
    assert h.job(job_id).status == JobStatus.QUEUED


# =========================================================
# 再レビュー（youtube:2 の13回目）の指摘への回帰テスト
# =========================================================

def test_jr_rereview13_a1_always_slow_reservation_still_progresses(tmp_path):
    """(A)1：予約の書き込みが毎回2秒かかっても、2本とも処理され、字幕の呼び出しの間は60秒以上あく。"""
    h = Harness(tmp_path)
    h.runner = JobRunner(h.store, h.caption, h.summarizer, h.drive, 155.0, clock=lambda: h.clock_now,
                         monotonic=lambda: (h.clock_now - T0).total_seconds(),
                         caption_margin_seconds=1.0)
    ids = h.add(V1, V2)
    original = h.store.set_caption_next_allowed_at

    def slow(when):
        h.clock_now = h.clock_now + timedelta(seconds=2)
        return original(when)

    h.store.set_caption_next_allowed_at = slow
    call_times = []
    original_fetch = h.caption.fetch
    h.caption.fetch = lambda vid: (call_times.append(h.clock_now), original_fetch(vid))[1]
    t = 0.0
    for _ in range(20):
        h.run(t)
        if all(h.job(i).status == JobStatus.COMPLETED for i in ids):
            break
        t = max(h.clock_now.timestamp() - T0.timestamp(), t) + 30
    assert all(h.job(i).status == JobStatus.COMPLETED for i in ids)
    assert len(call_times) == 2
    assert (call_times[1] - call_times[0]).total_seconds() >= 60
    # 残った予約は、最後に呼んだ時刻＋60秒以降
    assert (h.store.caption_next_allowed_at() - call_times[1]).total_seconds() >= 60


def test_jr_rereview13_margin_returns_to_base_after_fast_write(tmp_path):
    """1回だけ書き込みが遅くても、次に速く書けたら余裕は元（1秒）に戻り、予約は「呼んだ時刻＋61秒」になる。"""
    h = Harness(tmp_path)
    h.runner = JobRunner(h.store, h.caption, h.summarizer, h.drive, 155.0, clock=lambda: h.clock_now,
                         monotonic=lambda: (h.clock_now - T0).total_seconds(),
                         caption_margin_seconds=1.0)
    ids = h.add(V1, V2)
    _slow_reservation(h, 2)  # 最初の1回だけ2秒
    h.run(0)
    first = h.store.caption_next_allowed_at()
    r = (first - T0).total_seconds()
    assert h.run(r) == Result.COMPLETED
    assert h.store.caption_next_allowed_at() == at(r + 61)


# =========================================================
# 再レビュー（youtube:2 の14回目）の指摘への回帰テスト
# =========================================================

def _forever_harness(tmp_path, write_seconds):
    """run_forever を、テストの時計で動かす。待つと時計が進み、予約の書き込みには毎回 write_seconds 秒かかる。"""
    h = Harness(tmp_path)
    mono = lambda: (h.clock_now - T0).total_seconds()

    def wait(seconds):
        h.clock_now = h.clock_now + timedelta(seconds=seconds)

    h.runner = JobRunner(h.store, h.caption, h.summarizer, h.drive, 155.0, clock=lambda: h.clock_now,
                         caption_margin_seconds=1.0, monotonic=mono, wait=wait)
    original = h.store.set_caption_next_allowed_at

    def slow(when):
        h.clock_now = h.clock_now + timedelta(seconds=write_seconds)
        return original(when)

    h.store.set_caption_next_allowed_at = slow
    call_times = []
    original_fetch = h.caption.fetch

    def fetch(vid):
        call_times.append(h.clock_now)
        if len(call_times) >= 3:
            h.runner.stop()
        return original_fetch(vid)

    h.caption.fetch = fetch
    return h, call_times


def test_jr_rereview14_run_forever_wakes_at_reservation(tmp_path):
    """(A)：予約の書き込みが毎回2秒。3本の字幕の間隔は60秒以上で、予約の手前で起きて丸1分待つ（123秒）ことが無い。"""
    h, call_times = _forever_harness(tmp_path, 2)
    h.add(V1, V2, V3)
    h.runner.run_forever()
    gaps = [(b - a).total_seconds() for a, b in zip(call_times, call_times[1:])]
    assert len(call_times) == 3
    assert all(g >= 60 for g in gaps)
    assert all(g < 70 for g in gaps), gaps  # 予約の時刻に起きる（123秒にならない）


def test_jr_rereview14_run_forever_normal_writes_one_minute(tmp_path):
    """書き込みが速いときは、これまでどおりほぼ1分ごと（予約は呼んだ時刻＋61秒）。"""
    h, call_times = _forever_harness(tmp_path, 0)
    h.add(V1, V2, V3)
    h.runner.run_forever()
    gaps = [(b - a).total_seconds() for a, b in zip(call_times, call_times[1:])]
    assert all(60 <= g <= 61 for g in gaps), gaps


# =========================================================
# 再レビュー（youtube:2 の15回目）の指摘への回帰テスト
# =========================================================

def _forever(tmp_path, caption=None, stop_when=None):
    """run_forever を、テストの時計で動かす。stop_when(h) が真になったら止める。"""
    h = Harness(tmp_path, caption=caption)
    mono = lambda: (h.clock_now - T0).total_seconds()

    def wait(seconds):
        h.clock_now = h.clock_now + timedelta(seconds=seconds)
        if stop_when(h) or (h.clock_now - T0).total_seconds() > 3600:
            h.runner.stop()

    h.runner = JobRunner(h.store, h.caption, h.summarizer, h.drive, 155.0, clock=lambda: h.clock_now,
                         caption_margin_seconds=1.0, monotonic=mono, wait=wait)
    return h


def test_jr_rereview15_a1_reservation_does_not_delay_jobs_without_caption(tmp_path):
    """(A)1：1本目は開始30秒後に「あと59秒待て」。2本目は字幕を取り終えている。2本目は開始60秒後の周回で進む。"""
    done_at = {}
    h = _forever(tmp_path, stop_when=lambda h: len(done_at) == 2)
    slow_wait = SlowCaption(h, 30, CaptionResult(CaptionResult.WAIT, retry_after=59, error_code="CLIENT_RATE_LIMITED"))
    h.caption = slow_wait
    h.runner._caption = slow_wait
    ids = h.add(V1, V2)
    h.store.claim_next(T0)
    h.store.save_caption(ids[1], CAPTION_PAYLOAD, T0)
    h.store.requeue_interrupted(T0)  # 2本目は字幕保存済みで、要約から進める状態（1本目が先頭）
    original_complete = h.store.complete

    def complete(job_id, record, now):
        done_at[job_id] = now
        return original_complete(job_id, record, now)

    h.store.complete = complete
    h.runner.run_forever()
    assert (done_at[ids[1]] - T0).total_seconds() <= 61  # 予約（89秒）まで待たされない
    assert (done_at[ids[0]] - T0).total_seconds() >= 89  # 1本目は予約を守る
    assert h.caption.calls == [V1, V1]


def test_jr_rereview15_a2_reservation_read_failure_does_not_stop_loop(tmp_path):
    """(A)2：1本目の完了直後、起きる時刻を決めるための予約の読み取りが1回だけ失敗しても、順番係は続き2本目も進む。"""
    import sqlite3
    h = _forever(tmp_path, stop_when=lambda h: all(h.job(i).status == JobStatus.COMPLETED for i in h.ids))
    h.ids = h.add(V1, V2)
    original = h.store.caption_next_allowed_at
    state = {"calls": 0}

    def flaky():
        state["calls"] += 1
        if state["calls"] == 2:  # 1回目は字幕を呼ぶ前の確かめ、2回目が周回のあとの起きる時刻の計算
            raise sqlite3.OperationalError("database is locked")
        return original()

    h.store.caption_next_allowed_at = flaky
    h.runner.run_forever()
    assert all(h.job(i).status == JobStatus.COMPLETED for i in h.ids)
    assert h.caption.calls == [V1, V2]
