"""JobStore：ストックを SQLite に保存し、順番・重複・再挑戦・一時停止の規則を守る（設計書001 §5-1・§5-2・§6-2）。

規則はここだけに置く。時刻はすべて呼び出し元から `now`（タイムゾーン付き datetime）で受け取る（テストで時計を渡すため）。
SQL は必ずプレースホルダで書く。公開する job_id は UUID4、内部の連番は外へ出さない。
"""

import hashlib
import json
import sqlite3
import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import quote

from docs_worker.models import SearchResult


class JobStatus:
    QUEUED = "queued"          # 待ち
    PROCESSING = "processing"  # 処理中
    RETRY_WAIT = "retry_wait"  # やり直し待ち
    COMPLETED = "completed"    # 完了
    FAILED = "failed"          # 失敗で確定


ACTIVE_STATUSES = (JobStatus.QUEUED, JobStatus.PROCESSING, JobStatus.RETRY_WAIT)


class Stage:
    CAPTION = "caption"   # 字幕
    SUMMARY = "summary"   # 要約
    CREATE = "create"     # 書き出し：作成
    FINISH = "finish"     # 書き出し：仕上げ（ページ区切りなし・サムネイル）
    CHECK = "check"       # 作成結果不明のときの照合


class DocKind:
    SUMMARY = "summary"
    CAPTION_FAILED = "caption_failed"   # 【文字起こし失敗】
    SUMMARY_FAILED = "summary_failed"   # 【要約失敗】


class CreationState:
    CREATING = "creating"  # 作成中（要求を出した。結果はまだ保存していない）
    CREATED = "created"    # 作れた
    REJECTED = "rejected"  # 作れなかったと確定（4xx）。探さずに作り直してよい
    UNKNOWN = "unknown"    # 結果不明（応答なし・5xx）。照合してから決める


class FailureOutcome:
    RETRY = "retry"                                  # 1回目。やり直し待ちへ
    MAKE_FAILURE_DOCUMENT = "make_failure_document"  # 字幕・要約の2回目。失敗ドキュメントを作る
    FAILED_NO_DOCUMENT = "failed_no_document"        # 作成の2回目。失敗で確定（ドキュメント無し）
    COMPLETED_LAYOUT_FAILED = "completed_layout_failed"  # 仕上げの2回目（要約ドキュメント）
    FAILED_FINAL = "failed_final"                    # 仕上げの2回目（失敗ドキュメント）。リンクを残して確定


class TransientAction:
    WAIT = "wait"
    SUMMARY_FAILURE = "summary_failure"   # 上限：要約の失敗1回として record_failure へ
    CAPTION_FAILURE = "caption_failure"   # 上限：字幕の失敗1回として record_failure へ
    PAUSE = "pause"                       # 上限：作成。Google に書き出せない状態が続いている
    COMPLETED_LAYOUT_FAILED = "completed_layout_failed"  # 上限：仕上げ。リンクを残して完了（ここで確定済み）
    FAILED_FINAL = "failed_final"         # 上限：失敗ドキュメントの仕上げ。リンクを残して確定（ここで確定済み）


class CheckAction:
    USE_FOUND = "use_found"   # あった。そのIDを使う
    WAIT = "wait"             # 次の照合まで待つ
    RECREATE = "recreate"     # 4回とも無いと確定。作り直してよい


# 規則の数値（§5-2）
RETRY_GAP_SECONDS = 60
TRANSIENT_LIMIT = 8
BACKOFF_BASE_SECONDS = 60
BACKOFF_CAP_SECONDS = 1800
# 照合の間隔：不明になってから1分以上 → 前回の照合から4分以上 → 10分以上 → 15分以上
CREATION_CHECK_INTERVALS = (60, 240, 600, 900)
CREATION_CHECKS_REQUIRED = 4
DUPLICATE_RECHECK_SECONDS = 1800
# 作成要求が続けて一時的な失敗（429 などの断り・503 などの結果不明）になったら、
# Google 側の不調が続いているとみなして一時停止する回数（一時的な失敗の上限と同じ。種類が混ざっても同じ回数で数える）
CREATE_ERROR_LIMIT = 8
_ID_CHUNK = 500
DEFAULT_PAUSE_PROBE_INTERVAL_SECONDS = 1800
STATUS_LIST_LIMIT = 50
STATUS_PAGE_SIZE = 20  # 状態ページの「完了」の1ページの件数（2026-11-29 ユーザーの依頼でページ分け）

# 今の状態の目印（設計書001-2 §5-1）。通し番号は worker_state の1行に置き、書き込みのトランザクションが
# 中身を変えるたびに、同じトランザクションの中で1つ増やす。salt は DB ごとの乱数で、目印を推測できない形にする
_MARK_SEQ_KEY = "status_change_seq"
_MARK_SALT_KEY = "status_mark_salt"

PAUSE_REASON_OPENAI = "OpenAI の残高・利用上限切れ"
PAUSE_REASON_GOOGLE_AUTH = "Google の許可切れ"
PAUSE_REASON_GOOGLE_DOWN = "Google に書き出せない状態が続いています"
REASON_NO_DOCUMENT = "Google ドキュメントを作れませんでした"

# 一時停止を解く手がかり（保存と同じ書き込みで確かめられたこと）
SIGNAL_OPENAI = "openai"              # 要約が作れた
SIGNAL_GOOGLE_AUTH = "google_auth"    # Google の許可で要求が通った
SIGNAL_GOOGLE_WRITE = "google_write"  # 文書を確保できた（作成に成功・照合で見つかった・仕上げまで完了）
_RESOLVED_BY = {
    PAUSE_REASON_OPENAI: SIGNAL_OPENAI,
    PAUSE_REASON_GOOGLE_AUTH: SIGNAL_GOOGLE_AUTH,
    PAUSE_REASON_GOOGLE_DOWN: SIGNAL_GOOGLE_WRITE,
}

_JST = timezone(timedelta(hours=9))


def _ts(now: datetime) -> float:
    if now.tzinfo is None:
        raise ValueError("now にはタイムゾーンが必要です")
    return now.timestamp()


def _dt(value: float | None) -> datetime | None:
    return datetime.fromtimestamp(value, tz=timezone.utc) if value is not None else None


@dataclass
class Job:
    job_id: str
    video_id: str
    source_url: str
    status: str
    caption_failures: int
    summary_failures: int
    create_failures: int
    finish_failures: int
    failure_history: list[dict]
    caption: dict | None
    failure_metadata: dict | None
    summary: dict | None
    usage: dict | None
    cost_usd: float | None
    summary_seconds: float | None
    doc_kind: str | None
    creation_state: str | None
    document_id: str | None
    unknown_since: datetime | None
    check_count: int
    next_check_at: datetime | None
    recreate_allowed: bool
    recreate_not_before: datetime | None
    recreated: bool
    duplicate_check_at: datetime | None
    duplicate_ids: list[str]
    layout_failed: bool
    document_missing: bool
    final_reason: str | None
    last_error: str | None
    processing_record: dict | None
    not_before: datetime | None
    created_at: datetime
    completed_at: datetime | None
    is_probe: bool = False

    @property
    def title(self) -> str | None:
        source = self.caption or self.failure_metadata or {}
        return source.get("title")

    @property
    def channel_name(self) -> str | None:
        source = self.caption or self.failure_metadata or {}
        return source.get("channel_name")

    @property
    def document_url(self) -> str | None:
        if not self.document_id:
            return None
        return f"https://docs.google.com/document/d/{self.document_id}/edit"


@dataclass(frozen=True)
class IntakeResult:
    accepted: list[dict]   # {"url", "video_id", "job_id"}
    merged: list[dict]     # 重複でまとめた分（既存の job_id を返す）
    queued_count: int      # いまの待ち本数（待ち・処理中・やり直し待ち）


@dataclass(frozen=True)
class TransientOutcome:
    action: str
    wait_seconds: float = 0.0
    attempts: int = 0
    failure_outcome: str | None = None  # 字幕・要約の上限で「失敗1回」を記録したときの FailureOutcome


@dataclass(frozen=True)
class CheckOutcome:
    action: str
    document_id: str | None = None
    duplicate_ids: tuple[str, ...] = ()
    not_before: datetime | None = None


@dataclass(frozen=True)
class TaggableDocument:
    """公開の札を足す対象の1本（設計書001-1 §6-2）。"""
    job_id: str
    video_id: str
    document_id: str


@dataclass(frozen=True)
class PauseState:
    paused: bool
    reason: str | None = None
    paused_at: datetime | None = None
    last_probe_at: datetime | None = None
    job_id: str | None = None  # 止めたときに待ちの先頭へ戻した1本（確かめはこの1本で行う）
    # Google に書き出せない状態が続いているか。理由（表示）が許可切れなどで上書きされても、
    # 文書を確保できる（作成に成功・照合で見つかる・完了）まで消さない
    write_outage: bool = False


class ProgressStage:
    """処理中の1本の段階（設計書001-2 §5-2）。DB の列ではなく、今ある列から決める。"""
    CAPTION = "caption"
    SUMMARY = "summary"
    DOCUMENT = "document"


class StepResult:
    """前の段階の結果。まだ何も無い（その段階より前に決まっていない）ときは None。"""
    DONE = "done"
    FAILED = "failed"
    SKIPPED = "skipped"


@dataclass(frozen=True)
class ProcessingProgress:
    """処理中の1本が、いまどの段階にいて、いつからか（設計書001-2 §5-2・§6-2）。"""
    stage: str                      # ProgressStage
    stage_started_at: datetime      # その段階の開始時刻
    started_at: datetime            # 今回の処理中になった時刻（last_attempt_at）
    caption_result: str | None = None   # StepResult
    summary_result: str | None = None


@dataclass(frozen=True)
class StatusSnapshot:
    pause: PauseState
    queued_count: int
    retry_wait_count: int
    processing: Job | None
    recent_completed: list[Job] = field(default_factory=list)
    failed: list[Job] = field(default_factory=list)
    cost_today_usd: float = 0.0
    cost_total_usd: float = 0.0
    cost_month_usd: float = 0.0  # 今月（日本時間の暦の月）
    cost_last_month_usd: float = 0.0  # 先月
    month: int = 1  # 今月の月の数字（ページの見出し用）
    last_month: int = 12
    cost_by_day: tuple[float, ...] = ()  # 今月の1日から月末までの、日ごとの費用（日本時間）
    failed_cost_usd: dict[str, float] = field(default_factory=dict)  # 失敗で確定した1本ごとの、試行の費用の合計
    completed_total: int = 0
    page: int = 1
    page_count: int = 1
    change_mark: str = ""  # 表示と同じ読み取りで作った、今の状態の目印（設計書001-2 §5-1）
    processing_progress: ProcessingProgress | None = None  # 処理中の1本の段階。処理中が無ければ None
    caption_next_allowed_at: datetime | None = None  # 字幕 API を次に呼んでよい時刻（同じ読み取りで読む。無ければ None）
    next_queued_ready_at: datetime | None = None  # 待ちの中で次に始まる1本が、始められる時刻（待ちが無ければ None）
    next_queued_has_caption: bool = False  # その1本が字幕を取り終えているか（取り終えていれば、字幕 API を待たない）


_SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL UNIQUE,
    video_id TEXT NOT NULL,
    source_url TEXT NOT NULL,
    status TEXT NOT NULL,
    claimed_from TEXT,
    queue_pos REAL NOT NULL,
    not_before REAL NOT NULL DEFAULT 0,
    last_attempt_at REAL,
    caption_failures INTEGER NOT NULL DEFAULT 0,
    summary_failures INTEGER NOT NULL DEFAULT 0,
    create_failures INTEGER NOT NULL DEFAULT 0,
    finish_failures INTEGER NOT NULL DEFAULT 0,
    failure_history TEXT NOT NULL DEFAULT '[]',
    transient_stage TEXT,
    transient_count INTEGER NOT NULL DEFAULT 0,
    caption_json TEXT,
    failure_metadata_json TEXT,
    summary_json TEXT,
    usage_json TEXT,
    cost_usd REAL,
    summary_seconds REAL,
    summary_saved_at REAL,
    doc_kind TEXT,
    creation_state TEXT,
    document_id TEXT,
    unknown_since REAL,
    check_count INTEGER NOT NULL DEFAULT 0,
    next_check_at REAL,
    recreate_allowed INTEGER NOT NULL DEFAULT 0,
    create_error_streak INTEGER NOT NULL DEFAULT 0,
    recreate_not_before REAL,
    recreated INTEGER NOT NULL DEFAULT 0,
    duplicate_check_at REAL,
    duplicate_ids TEXT NOT NULL DEFAULT '[]',
    layout_failed INTEGER NOT NULL DEFAULT 0,
    document_missing INTEGER NOT NULL DEFAULT 0,
    final_reason TEXT,
    last_error TEXT,
    processing_record TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL,
    completed_at REAL
);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status, queue_pos);
CREATE INDEX IF NOT EXISTS idx_jobs_video ON jobs(video_id, status);
CREATE TABLE IF NOT EXISTS summary_costs (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL,
    succeeded INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    usage_json TEXT,
    recorded_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_summary_costs_at ON summary_costs(recorded_at);
CREATE TABLE IF NOT EXISTS worker_state (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
"""


def _loads(text: str | None, default=None):
    return json.loads(text) if text else default


def _dumps(value) -> str | None:
    return None if value is None else json.dumps(value, ensure_ascii=False)


class StoreUnavailable(RuntimeError):
    """読むだけで開くとき、DB か jobs の表が無い（パスの誤りを「対象0本」と取り違えないため）。"""


class JobStore:
    def __init__(self, db_path: str | Path, pause_probe_interval_seconds: float = DEFAULT_PAUSE_PROBE_INTERVAL_SECONDS,
                 read_only: bool = False):
        """read_only=True なら、今ある DB を SQLite の mode=ro で開く。ファイルも表も作らない（設計書001-1 の足し込み用）。"""
        self._db_path = str(db_path)
        self._probe_interval = float(pause_probe_interval_seconds)
        self._lock = threading.Lock()
        self._read_only = read_only
        if read_only:
            self._check_readable()
            return
        if self._db_path != ":memory:":
            Path(self._db_path).parent.mkdir(parents=True, exist_ok=True)
        conn = self._connect()
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
            conn.execute("INSERT OR IGNORE INTO worker_state (key, value) VALUES (?, lower(hex(randomblob(16))))",
                         (_MARK_SALT_KEY,))
        finally:
            conn.close()

    # --- 接続 ---

    def _connect(self) -> sqlite3.Connection:
        if self._read_only:
            conn = sqlite3.connect(f"file:{quote(self._db_path)}?mode=ro", uri=True, timeout=10,
                                   isolation_level=None, check_same_thread=False)
        else:
            conn = sqlite3.connect(self._db_path, timeout=10, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=10000")
        if not self._read_only:
            conn.execute("PRAGMA synchronous=NORMAL")
        return conn

    def _check_readable(self) -> None:
        if self._db_path == ":memory:" or not Path(self._db_path).is_file():
            raise StoreUnavailable("DB のファイルがありません")
        try:
            conn = self._connect()
            try:
                found = conn.execute(
                    "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'jobs'").fetchone()
            finally:
                conn.close()
        except sqlite3.Error:
            raise StoreUnavailable("DB を開けません") from None
        if not found:
            raise StoreUnavailable("DB に jobs の表がありません")

    @contextmanager
    def _tx(self):
        """書き込み用のトランザクション（BEGIN IMMEDIATE）。1つの判断と保存を同じ書き込みにまとめる。

        中身が変わったときは、同じトランザクションの中で、書き込みの通し番号（今の状態の目印の元。§5-1）を1つ増やす。
        巻き戻れば通し番号も巻き戻る。何も書かなかった（取り出す1本が無かったなど）ときは増やさない。"""
        with self._lock:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                changes_before = conn.total_changes
                yield conn
                if conn.total_changes != changes_before:
                    conn.execute(
                        "INSERT INTO worker_state (key, value) VALUES (?, '1')"
                        " ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1", (_MARK_SEQ_KEY,))
                conn.execute("COMMIT")
            except BaseException:
                conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    @contextmanager
    def _read(self):
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    # --- 行 → Job ---

    @staticmethod
    def _to_job(row: sqlite3.Row) -> Job:
        return Job(
            job_id=row["job_id"],
            video_id=row["video_id"],
            source_url=row["source_url"],
            status=row["status"],
            caption_failures=row["caption_failures"],
            summary_failures=row["summary_failures"],
            create_failures=row["create_failures"],
            finish_failures=row["finish_failures"],
            failure_history=_loads(row["failure_history"], []),
            caption=_loads(row["caption_json"]),
            failure_metadata=_loads(row["failure_metadata_json"]),
            summary=_loads(row["summary_json"]),
            usage=_loads(row["usage_json"]),
            cost_usd=row["cost_usd"],
            summary_seconds=row["summary_seconds"],
            doc_kind=row["doc_kind"],
            creation_state=row["creation_state"],
            document_id=row["document_id"],
            unknown_since=_dt(row["unknown_since"]),
            check_count=row["check_count"],
            next_check_at=_dt(row["next_check_at"]),
            recreate_allowed=bool(row["recreate_allowed"]),
            recreate_not_before=_dt(row["recreate_not_before"]),
            recreated=bool(row["recreated"]),
            duplicate_check_at=_dt(row["duplicate_check_at"]),
            duplicate_ids=_loads(row["duplicate_ids"], []),
            layout_failed=bool(row["layout_failed"]),
            document_missing=bool(row["document_missing"]),
            final_reason=row["final_reason"],
            last_error=row["last_error"],
            processing_record=_loads(row["processing_record"]),
            not_before=_dt(row["not_before"]) if row["not_before"] else None,
            created_at=_dt(row["created_at"]),
            completed_at=_dt(row["completed_at"]),
        )

    @staticmethod
    def _row(conn: sqlite3.Connection, job_id: str) -> sqlite3.Row:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
        if row is None:
            raise KeyError("指定の job_id はストックにありません")
        return row

    @staticmethod
    def _update(conn: sqlite3.Connection, job_id: str, now_ts: float, **values) -> None:
        values["updated_at"] = now_ts
        columns = ", ".join(f"{name} = ?" for name in values)  # 列名はこのモジュールの定数だけ
        conn.execute(f"UPDATE jobs SET {columns} WHERE job_id = ?", (*values.values(), job_id))

    @staticmethod
    def _front_pos(conn: sqlite3.Connection) -> float:
        row = conn.execute("SELECT MIN(queue_pos) FROM jobs").fetchone()
        return (row[0] if row[0] is not None else 0.0) - 1.0

    # --- 受付 ---

    def add_videos(self, video_refs: list[tuple[str, str]], now: datetime) -> IntakeResult:
        """受付。video_refs は (動画ID, 受け取った URL) の並び。ストック内（と同じ要求内）の重複はまとめる。"""
        now_ts = _ts(now)
        accepted: list[dict] = []
        merged: list[dict] = []
        with self._tx() as conn:
            placeholders = ",".join("?" for _ in ACTIVE_STATUSES)
            next_pos = (conn.execute("SELECT MAX(queue_pos) FROM jobs").fetchone()[0] or 0.0) + 1.0
            for video_id, url in video_refs:
                row = conn.execute(
                    f"SELECT job_id FROM jobs WHERE video_id = ? AND status IN ({placeholders}) ORDER BY seq LIMIT 1",
                    (video_id, *ACTIVE_STATUSES),
                ).fetchone()
                if row is not None:
                    merged.append({"url": url, "video_id": video_id, "job_id": row["job_id"]})
                    continue
                job_id = str(uuid.uuid4())
                conn.execute(
                    "INSERT INTO jobs (job_id, video_id, source_url, status, queue_pos, created_at, updated_at)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (job_id, video_id, url, JobStatus.QUEUED, next_pos, now_ts, now_ts),
                )
                next_pos += 1.0
                accepted.append({"url": url, "video_id": video_id, "job_id": job_id})
            queued_count = conn.execute(
                f"SELECT COUNT(*) FROM jobs WHERE status IN ({placeholders})", ACTIVE_STATUSES
            ).fetchone()[0]
        return IntakeResult(accepted=accepted, merged=merged, queued_count=queued_count)

    # --- 次の1本 ---

    def claim_next(self, now: datetime, force_probe: bool = False) -> Job | None:
        """§4-2 の規則で次の1本を選び「処理中」にする。一時停止中は確かめの時刻が来たときだけ待ちの先頭を返す。"""
        now_ts = _ts(now)
        with self._tx() as conn:
            pause = self._pause_state(conn)
            is_probe = False
            row = None
            if pause.paused:
                last = _ts(pause.last_probe_at) if pause.last_probe_at else _ts(pause.paused_at)
                if not force_probe and now_ts - last < self._probe_interval:
                    return None
                paused_job = None
                if pause.job_id:
                    paused_job = conn.execute(
                        "SELECT * FROM jobs WHERE job_id = ? AND status IN (?, ?)",
                        (pause.job_id, JobStatus.QUEUED, JobStatus.RETRY_WAIT),
                    ).fetchone()
                if paused_job is not None:
                    if paused_job["not_before"] > now_ts:
                        # 止めた1本の予定（照合の時刻など）がまだ来ていない。確かめは予定が来てから行う
                        return None
                    row = paused_job
                self._write_pause(conn, PauseState(True, pause.reason, pause.paused_at, now, pause.job_id,
                                                   pause.write_outage))
                is_probe = True
            if row is None:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? AND not_before <= ? ORDER BY queue_pos LIMIT 1",
                    (JobStatus.QUEUED, now_ts),
                ).fetchone()
            if row is None:
                row = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? AND not_before <= ? ORDER BY last_attempt_at, queue_pos LIMIT 1",
                    (JobStatus.RETRY_WAIT, now_ts),
                ).fetchone()
            if row is None:
                return None
            self._update(
                conn, row["job_id"], now_ts,
                status=JobStatus.PROCESSING, claimed_from=row["status"], last_attempt_at=now_ts,
            )
            job = self._to_job(self._row(conn, row["job_id"]))
        job.is_probe = is_probe
        return job

    # --- 段階ごとの保存 ---

    def save_caption(self, job_id: str, caption_payload: dict, now: datetime) -> None:
        """段階1。取れた字幕と動画情報を保存する。"""
        with self._tx() as conn:
            self._update(conn, job_id, _ts(now), caption_json=_dumps(caption_payload),
                         transient_stage=None, transient_count=0, last_error=None)

    def save_summary(self, job_id: str, summary: dict, usage_and_cost: dict, now: datetime) -> None:
        """段階2。要約・使用量・費用を保存する。

        費用は試行ごとの記録（summary_costs）にも1件残す。費用の合計（今日・今月・先月・全期間）は、成功・失敗を含む
        この試行ごとの記録から数える（失敗した試行の分は record_summary_attempt_cost が残す）。
        OpenAI の残高切れで止めていたときは、要約を保存できたこと自体が回復の確かめなので、同じ書き込みで再開する。
        """
        with self._tx() as conn:
            self._update(
                conn, job_id, _ts(now),
                summary_json=_dumps(summary),
                usage_json=_dumps(usage_and_cost.get("usage") or {}),
                cost_usd=float(usage_and_cost.get("cost_usd") or 0.0),
                summary_seconds=float(usage_and_cost.get("seconds") or 0.0),
                summary_saved_at=_ts(now),
                transient_stage=None, transient_count=0, last_error=None,
            )
            self._insert_cost(conn, job_id, True, usage_and_cost, _ts(now))
            self._resolve_in_tx(conn, {SIGNAL_OPENAI})

    @staticmethod
    def _insert_cost(conn: sqlite3.Connection, job_id: str, succeeded: bool, usage_and_cost: dict, now_ts: float) -> None:
        conn.execute(
            "INSERT INTO summary_costs (job_id, succeeded, cost_usd, usage_json, recorded_at) VALUES (?, ?, ?, ?, ?)",
            (job_id, 1 if succeeded else 0, float(usage_and_cost.get("cost_usd") or 0.0),
             _dumps(usage_and_cost.get("usage") or {}), now_ts),
        )

    def record_summary_attempt_cost(self, job_id: str, usage_and_cost: dict, now: datetime) -> None:
        """要約が失敗しても使用量が返ったときは、その試行の費用を残す（費用の合計に入れるため）。"""
        if not float(usage_and_cost.get("cost_usd") or 0.0):
            return
        with self._tx() as conn:
            self._row(conn, job_id)
            self._insert_cost(conn, job_id, False, usage_and_cost, _ts(now))

    def mark_document_creation_started(self, job_id: str, kind: str, now: datetime) -> None:
        """段階3の開始。「作成中」と、作るドキュメントの種類を保存する。"""
        with self._tx() as conn:
            self._update(conn, job_id, _ts(now), doc_kind=kind, creation_state=CreationState.CREATING)

    def save_document_id(self, job_id: str, document_id: str, now: datetime) -> None:
        """段階3。作れたドキュメントの ID を保存する。"""
        with self._tx() as conn:
            self._update(conn, job_id, _ts(now), document_id=document_id, creation_state=CreationState.CREATED,
                         transient_stage=None, transient_count=0, last_error=None)

    def complete(self, job_id: str, processing_record: dict | None, now: datetime) -> Job:
        """完了にする（失敗ドキュメントの場合は「失敗で確定」にする）。"""
        now_ts = _ts(now)
        with self._tx() as conn:
            row = self._row(conn, job_id)
            status = JobStatus.COMPLETED if row["doc_kind"] in (None, DocKind.SUMMARY) else JobStatus.FAILED
            values = dict(status=status, completed_at=now_ts, processing_record=_dumps(processing_record),
                          transient_stage=None, transient_count=0)
            if status == JobStatus.FAILED and not row["final_reason"]:
                values["final_reason"] = self._failure_reason(row)
            if row["recreated"]:
                values["duplicate_check_at"] = now_ts + DUPLICATE_RECHECK_SECONDS
            self._update(conn, job_id, now_ts, **values)
            # 完了は仕上げ（Docs への書き込み）が通ったあとにだけ呼ばれる。Google が直った確かめなので、同じ書き込みで再開する
            self._resolve_in_tx(conn, {SIGNAL_GOOGLE_AUTH, SIGNAL_GOOGLE_WRITE})
            return self._to_job(self._row(conn, job_id))

    @staticmethod
    def _failure_reason(row: sqlite3.Row) -> str | None:
        history = _loads(row["failure_history"], [])
        return history[-1].get("error_code") if history else None

    # --- 失敗（回数に数える） ---

    def record_failure(self, job_id: str, stage: str, failure: dict, now: datetime,
                       retry_after: float | None = None, defer_on_make: bool = False) -> str:
        """段階ごとに失敗を数える。2回目で失敗ドキュメントの種類を同じ書き込みで保存する。戻り値は FailureOutcome。

        retry_after は、この失敗の応答が「この秒数待て」と言っていたときの秒数。次の試行は、やり直しの1分と
        この秒数のうち遅い方まで待つ。defer_on_make は、失敗ドキュメントを作ると決まったときに、同じ書き込みで
        1分後へ後回しにする（想定外の例外のあと、処理中のまま残さないため）。
        """
        with self._tx() as conn:
            return self._record_failure_tx(conn, job_id, stage, failure, now, retry_after, defer_on_make)

    def _record_failure_tx(self, conn: sqlite3.Connection, job_id: str, stage: str, failure: dict, now: datetime,
                           retry_after: float | None = None, defer_on_make: bool = False) -> str:
        now_ts = _ts(now)
        row = self._row(conn, job_id)
        history = _loads(row["failure_history"], [])
        entry = {"stage": stage, "error_code": failure.get("error_code"), "at": now.isoformat()}
        history.append(entry)
        values: dict = dict(failure_history=_dumps(history), last_error=failure.get("error_code"),
                            transient_stage=None, transient_count=0)
        if stage == Stage.CREATE:
            # 待っても直らない失敗を挟んだら、一時的な失敗の「続けて何回」は数え直す
            values["create_error_streak"] = 0
        if failure.get("metadata"):
            values["failure_metadata_json"] = _dumps(failure["metadata"])

        column = {Stage.CAPTION: "caption_failures", Stage.SUMMARY: "summary_failures",
                  Stage.CREATE: "create_failures", Stage.FINISH: "finish_failures"}[stage]
        count = row[column] + 1
        values[column] = count

        if count < 2:
            wait = max(float(RETRY_GAP_SECONDS), float(retry_after or 0))
            values.update(status=JobStatus.RETRY_WAIT, not_before=now_ts + wait)
            outcome = FailureOutcome.RETRY
        elif stage in (Stage.CAPTION, Stage.SUMMARY):
            kind = DocKind.CAPTION_FAILED if stage == Stage.CAPTION else DocKind.SUMMARY_FAILED
            # 失敗ドキュメントの作成は書き出しの段階として新しく数える
            values.update(doc_kind=kind, creation_state=None, document_id=None,
                          create_failures=0, finish_failures=0, final_reason=failure.get("error_code"))
            if defer_on_make:
                values.update(status=self._back_status(row), not_before=now_ts + RETRY_GAP_SECONDS)
            outcome = FailureOutcome.MAKE_FAILURE_DOCUMENT
        elif stage == Stage.CREATE:
            values.update(status=JobStatus.FAILED, document_missing=1, final_reason=REASON_NO_DOCUMENT,
                          completed_at=now_ts)
            outcome = FailureOutcome.FAILED_NO_DOCUMENT
        else:
            outcome = self._finalize_layout_failed(row, values, now_ts)
        self._update(conn, job_id, now_ts, **values)
        return outcome

    @staticmethod
    def _finalize_layout_failed(row: sqlite3.Row, values: dict, now_ts: float) -> str:
        """仕上げを諦めたとき。ドキュメントは使える状態のままリンクを残す。"""
        values.update(layout_failed=1, completed_at=now_ts)
        if row["recreated"]:
            values["duplicate_check_at"] = now_ts + DUPLICATE_RECHECK_SECONDS
        if row["doc_kind"] in (None, DocKind.SUMMARY):
            values["status"] = JobStatus.COMPLETED
            return FailureOutcome.COMPLETED_LAYOUT_FAILED
        values["status"] = JobStatus.FAILED
        return FailureOutcome.FAILED_FINAL

    # --- 失敗に数えない後回し ---

    def record_transient_error(self, job_id: str, stage: str, retry_after: float | None, now: datetime) -> TransientOutcome:
        """一時的な失敗。回数に数えずに待つ時刻を決める。同じ段階で8回続いたら上限の行き先を返す。

        字幕・要約の上限は、「失敗1回」の記録（失敗回数・次の時刻・Retry-After）まで同じ書き込みで済ませ、
        その結果を failure_outcome に入れて返す（上限の記録と失敗の記録の間で止まっても、どちらも失われない）。
        """
        with self._tx() as conn:
            return self._record_transient_tx(conn, job_id, stage, retry_after, now)

    def _record_transient_tx(self, conn: sqlite3.Connection, job_id: str, stage: str, retry_after: float | None,
                             now: datetime) -> "TransientOutcome":
        now_ts = _ts(now)
        row = self._row(conn, job_id)
        count = row["transient_count"] + 1 if row["transient_stage"] == stage else 1
        extra: dict = {}
        if stage == Stage.CREATE:
            # 作成は、429 などの断りと 503 などの結果不明を同じ回数で数える
            count = row["create_error_streak"] + 1
            extra["create_error_streak"] = count
        if count >= TRANSIENT_LIMIT and stage != Stage.CHECK:
            values: dict = dict(transient_stage=None, transient_count=0, last_error="TRANSIENT_LIMIT", **extra)
            if stage == Stage.SUMMARY:
                action = TransientAction.SUMMARY_FAILURE
            elif stage == Stage.CAPTION:
                action = TransientAction.CAPTION_FAILURE
            elif stage == Stage.CREATE:
                # 上限でも、待てと言われた時刻（Retry-After など）を保ったまま、同じ書き込みで一時停止する
                wait = float(retry_after) if retry_after else min(
                    BACKOFF_BASE_SECONDS * (2 ** (count - 1)), BACKOFF_CAP_SECONDS)
                values.update(not_before=now_ts + wait)
                action = TransientAction.PAUSE
            else:
                result = self._finalize_layout_failed(row, values, now_ts)
                action = (TransientAction.COMPLETED_LAYOUT_FAILED if result == FailureOutcome.COMPLETED_LAYOUT_FAILED
                          else TransientAction.FAILED_FINAL)
            self._update(conn, job_id, now_ts, **values)
            failure_outcome = None
            if action == TransientAction.PAUSE:
                self._pause_in_tx(conn, PAUSE_REASON_GOOGLE_DOWN, now, job_id)
            elif action in (TransientAction.SUMMARY_FAILURE, TransientAction.CAPTION_FAILURE):
                failure_outcome = self._record_failure_tx(
                    conn, job_id, stage, {"error_code": "TRANSIENT_LIMIT"}, now, retry_after)
            return TransientOutcome(action=action, attempts=count, failure_outcome=failure_outcome)

        wait = float(retry_after) if retry_after else min(
            BACKOFF_BASE_SECONDS * (2 ** (count - 1)), BACKOFF_CAP_SECONDS)
        values = dict(transient_stage=stage, transient_count=count, not_before=now_ts + wait,
                      status=self._back_status(row), last_error=f"TRANSIENT_{stage.upper()}", **extra)
        if stage == Stage.CHECK:
            values["next_check_at"] = now_ts + wait
        self._update(conn, job_id, now_ts, **values)
        return TransientOutcome(action=TransientAction.WAIT, wait_seconds=wait, attempts=count)

    @staticmethod
    def _back_status(row: sqlite3.Row) -> str:
        """後回しにするとき、取り出す前の列（待ち／やり直し待ち）へ戻す。"""
        return row["claimed_from"] if row["claimed_from"] in (JobStatus.QUEUED, JobStatus.RETRY_WAIT) else JobStatus.QUEUED

    def defer_without_counting(self, job_id: str, not_before: datetime, now: datetime,
                               reason: str = "CLIENT_RATE_LIMITED") -> None:
        """失敗に数えず後回しにする（字幕 API の CLIENT_RATE_LIMITED）。"""
        with self._tx() as conn:
            row = self._row(conn, job_id)
            self._update(conn, job_id, _ts(now), status=self._back_status(row), not_before=_ts(not_before),
                         last_error=reason)

    def defer_caption_rate_limited(self, job_id: str, retry_at: datetime, now: datetime) -> None:
        """字幕 API に断られた（CLIENT_RATE_LIMITED）。次に呼んでよい時刻と、この1本の後回しを同じ書き込みで残す。"""
        with self._tx() as conn:
            self._write_caption_next_allowed(conn, retry_at)
            row = self._row(conn, job_id)
            self._update(conn, job_id, _ts(now), status=self._back_status(row), not_before=_ts(retry_at),
                         last_error="CLIENT_RATE_LIMITED")

    def record_summary_failure(self, job_id: str, kind: str, usage_and_cost: dict, retry_after: float | None,
                               error_code: str | None, now: datetime) -> str:
        """要約がうまくいかなかった1回を、1回の書き込みで記録する。

        使用量が返った試行の費用、残高切れの一時停止、一時的な失敗の待ち（上限なら失敗1回）、その他の失敗1回を、
        途中で止まっても一部だけ残ることが無いようにまとめて保存する。
        戻り値は "paused" / "wait" / FailureOutcome のどれか。
        """
        with self._tx() as conn:
            row = self._row(conn, job_id)
            if float(usage_and_cost.get("cost_usd") or 0.0):
                self._insert_cost(conn, job_id, False, usage_and_cost, _ts(now))
            if kind == "exhausted":
                self._pause_in_tx(conn, PAUSE_REASON_OPENAI, now, job_id)
                return "paused"
            if kind == "transient":
                outcome = self._record_transient_tx(conn, job_id, Stage.SUMMARY, retry_after, now)
                return "wait" if outcome.action == TransientAction.WAIT else outcome.failure_outcome
            del row
            return self._record_failure_tx(conn, job_id, Stage.SUMMARY, {"error_code": error_code or "SUMMARY_FAILED"},
                                           now, retry_after)

    def record_create_rejected(self, job_id: str, error_kind: str, retry_after: float | None,
                               error_code: str | None, now: datetime) -> str:
        """作成を断られた（作れなかったと確定）1回を、1回の書き込みで記録する。

        「断られた」の保存と、許可切れの一時停止・一時的な失敗の待ち（上限なら一時停止）・待っても直らない失敗1回を
        まとめて保存する（間で止まると、すぐに作り直して待ち時間や回数が失われるため）。
        戻り値は "paused" / "wait" / FailureOutcome のどれか。error_kind は auth_expired / transient / permanent。
        """
        with self._tx() as conn:
            self._update(conn, job_id, _ts(now), creation_state=CreationState.REJECTED)
            if error_kind == "auth_expired":
                self._pause_in_tx(conn, PAUSE_REASON_GOOGLE_AUTH, now, job_id)
                return "paused"
            if error_kind == "transient":
                outcome = self._record_transient_tx(conn, job_id, Stage.CREATE, retry_after, now)
                return "paused" if outcome.action == TransientAction.PAUSE else "wait"
            return self._record_failure_tx(conn, job_id, Stage.CREATE, {"error_code": error_code}, now)

    # --- 作成の結果と照合 ---

    def record_creation_outcome(self, job_id: str, outcome: str, now: datetime, document_id: str | None = None,
                                retry_after: float | None = None) -> int:
        """作成要求の結果（created / rejected / unknown）を保存する。unknown は時刻を残し、照合の回数を0から数える。

        戻り値は、作成要求が続けて一時的な失敗（断り・結果不明）になった回数（照合の回数とは別に数える。作れたら0に戻る）。
        unknown で retry_after（503 の Retry-After など）があれば、作り直してよい最も早い時刻として、照合の予定とは別に保存する。
        """
        streak = 0
        now_ts = _ts(now)
        with self._tx() as conn:
            if outcome == CreationState.CREATED:
                if not document_id:
                    raise ValueError("作れたときは document_id が必要です")
                self._update(conn, job_id, now_ts, creation_state=CreationState.CREATED, document_id=document_id,
                             create_error_streak=0, recreate_not_before=None,
                             transient_stage=None, transient_count=0, last_error=None)
                # 文書を作れた＝書き出しも許可も直った。ドキュメントIDの保存と同じ書き込みで再開する
                self._resolve_in_tx(conn, {SIGNAL_GOOGLE_AUTH, SIGNAL_GOOGLE_WRITE})
            elif outcome == CreationState.REJECTED:
                self._update(conn, job_id, now_ts, creation_state=CreationState.REJECTED)
            elif outcome == CreationState.UNKNOWN:
                row = self._row(conn, job_id)
                next_check = now_ts + CREATION_CHECK_INTERVALS[0]
                streak = row["create_error_streak"] + 1
                self._update(
                    conn, job_id, now_ts, create_error_streak=streak,
                    recreate_not_before=now_ts + float(retry_after) if retry_after else None,
                    creation_state=CreationState.UNKNOWN, unknown_since=now_ts, check_count=0,
                    next_check_at=next_check, recreate_allowed=0,
                    status=self._back_status(row), not_before=next_check, last_error="CREATION_UNKNOWN",
                )
                if streak >= CREATE_ERROR_LIMIT:
                    # 8回目の失敗・照合の予定・全体の一時停止を同じ書き込みにする（間で止まっても停止が失われない）
                    self._pause_in_tx(conn, PAUSE_REASON_GOOGLE_DOWN, now, job_id)
            else:
                raise ValueError("作成の結果の種類が正しくありません")
        return streak

    def record_creation_check(self, job_id: str, search_result: SearchResult, now: datetime) -> CheckOutcome:
        """照合1回分を保存する。4回とも「無いと確定」なら作り直してよいと保存して返す。"""
        if search_result.kind == SearchResult.UNKNOWN:
            outcome = self.record_transient_error(job_id, Stage.CHECK, search_result.retry_after, now)
            return CheckOutcome(action=CheckAction.WAIT, not_before=now + timedelta(seconds=outcome.wait_seconds))

        now_ts = _ts(now)
        with self._tx() as conn:
            row = self._row(conn, job_id)
            # 検索の応答が返った＝Google の許可は直っている（書き出しの不調からの回復は、見つかったときだけ）
            self._resolve_in_tx(conn, {SIGNAL_GOOGLE_AUTH})
            if search_result.kind == SearchResult.FOUND and search_result.files:
                chosen, duplicates = _pick_earliest(search_result)
                self._resolve_in_tx(conn, {SIGNAL_GOOGLE_AUTH, SIGNAL_GOOGLE_WRITE})
                self._update(conn, job_id, now_ts, creation_state=CreationState.CREATED, document_id=chosen,
                             create_error_streak=0,
                             duplicate_ids=_dumps(sorted(set(_loads(row["duplicate_ids"], [])) | set(duplicates))),
                             next_check_at=None, transient_stage=None, transient_count=0, last_error=None)
                return CheckOutcome(action=CheckAction.USE_FOUND, document_id=chosen, duplicate_ids=tuple(duplicates))

            count = row["check_count"] + 1
            if count >= CREATION_CHECKS_REQUIRED:
                self._update(conn, job_id, now_ts, check_count=count, recreate_allowed=1, recreated=1,
                             next_check_at=None, transient_stage=None, transient_count=0)
                return CheckOutcome(action=CheckAction.RECREATE)
            next_check = now_ts + CREATION_CHECK_INTERVALS[count]
            self._update(conn, job_id, now_ts, check_count=count, next_check_at=next_check,
                         status=self._back_status(row), not_before=next_check,
                         transient_stage=None, transient_count=0)
            return CheckOutcome(action=CheckAction.WAIT, not_before=_dt(next_check))

    def due_creation_checks(self, now: datetime) -> list[Job]:
        """照合の時刻を過ぎた1本を返す（止まっていて過ぎた分も、1本につき1回だけ。返したあとは次の時刻が実際の照合で決まる）。"""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE creation_state = ? AND recreate_allowed = 0 AND next_check_at <= ?"
                " AND status IN (?, ?, ?) ORDER BY next_check_at",
                (CreationState.UNKNOWN, _ts(now), *ACTIVE_STATUSES),
            ).fetchall()
        return [self._to_job(row) for row in rows]

    def due_duplicate_checks(self, now: datetime) -> list[Job]:
        """作り直した1本の、完了後の探し直しの時刻を過ぎたものを返す。"""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT * FROM jobs WHERE duplicate_check_at IS NOT NULL AND duplicate_check_at <= ? ORDER BY duplicate_check_at",
                (_ts(now),),
            ).fetchall()
        return [self._to_job(row) for row in rows]

    def record_duplicate_check(self, job_id: str, search_result: SearchResult, now: datetime) -> list[str]:
        """完了後の探し直しの結果を保存する。保存済みのIDは決して変えず、それ以外の一致だけを重複として記録する。"""
        now_ts = _ts(now)
        with self._tx() as conn:
            row = self._row(conn, job_id)
            if search_result.kind == SearchResult.UNKNOWN:
                wait = max(BACKOFF_BASE_SECONDS * 10, float(search_result.retry_after or 0))
                self._update(conn, job_id, now_ts, duplicate_check_at=now_ts + wait)
                return []
            known = set(_loads(row["duplicate_ids"], []))
            found = {f.id for f in search_result.files} - {row["document_id"]}
            self._update(conn, job_id, now_ts, duplicate_ids=_dumps(sorted(known | found)), duplicate_check_at=None)
            return sorted(found - known)

    # --- 一時停止 ---

    @staticmethod
    def _pause_state(conn: sqlite3.Connection) -> PauseState:
        row = conn.execute("SELECT value FROM worker_state WHERE key = 'pause'").fetchone()
        if row is None:
            return PauseState(paused=False)
        data = json.loads(row["value"])
        return PauseState(paused=bool(data.get("paused")), reason=data.get("reason"),
                          paused_at=_dt(data.get("paused_at")), last_probe_at=_dt(data.get("last_probe_at")),
                          job_id=data.get("job_id"), write_outage=bool(data.get("write_outage")))

    @staticmethod
    def _write_pause(conn: sqlite3.Connection, state: PauseState) -> None:
        value = json.dumps({
            "paused": state.paused, "reason": state.reason,
            "paused_at": _ts(state.paused_at) if state.paused_at else None,
            "last_probe_at": _ts(state.last_probe_at) if state.last_probe_at else None,
            "job_id": state.job_id,
            "write_outage": state.write_outage,
        }, ensure_ascii=False)
        conn.execute("INSERT INTO worker_state (key, value) VALUES ('pause', ?)"
                     " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (value,))

    def pause(self, reason: str, now: datetime, job_id: str | None = None) -> None:
        """一時停止。job_id があれば、その1本を失敗に数えず待ちの先頭に戻す。"""
        with self._tx() as conn:
            self._pause_in_tx(conn, reason, now, job_id)

    def _pause_in_tx(self, conn: sqlite3.Connection, reason: str, now: datetime, job_id: str | None) -> None:
        current = self._pause_state(conn)
        paused_at = current.paused_at if current.paused else now
        write_outage = (current.paused and current.write_outage) or reason == PAUSE_REASON_GOOGLE_DOWN
        self._write_pause(conn, PauseState(True, reason, paused_at, now, job_id or current.job_id, write_outage))
        if job_id is not None:
            # 待つ時刻（照合の予定・Retry-After など）はそのまま保つ。止めても、再起動しても、繰り上げない
            self._update(conn, job_id, _ts(now), status=JobStatus.QUEUED, queue_pos=self._front_pos(conn),
                         transient_stage=None, transient_count=0, last_error="PAUSED")

    def _resolve_in_tx(self, conn: sqlite3.Connection, signals: set[str]) -> None:
        """呼び出し元の保存と同じ書き込みで、直ったと分かった原因を解く。

        signals は、この保存で確かめられたこと（要約が作れた・Google の許可が通った・文書を確保できた）。
        いまの理由が解けても、書き出し障害がまだ残っていれば、理由を「書き出せない状態」に戻して止めたままにする。
        """
        current = self._pause_state(conn)
        if not current.paused:
            return
        write_outage = current.write_outage and SIGNAL_GOOGLE_WRITE not in signals
        reason_resolved = _RESOLVED_BY.get(current.reason) in signals
        if reason_resolved and not write_outage:
            self._write_pause(conn, PauseState(paused=False))
        elif reason_resolved or write_outage != current.write_outage:
            reason = PAUSE_REASON_GOOGLE_DOWN if write_outage and reason_resolved else current.reason
            self._write_pause(conn, PauseState(True, reason, current.paused_at, current.last_probe_at,
                                               current.job_id, write_outage))

    def resume(self) -> None:
        with self._tx() as conn:
            self._write_pause(conn, PauseState(paused=False))

    # --- 字幕 API の間隔（再起動をまたいで守る） ---

    def caption_next_allowed_at(self) -> datetime | None:
        """字幕 API を次に呼んでよい時刻。worker を再起動しても1分の間隔を守るため、SQLite に残す。"""
        with self._read() as conn:
            row = conn.execute("SELECT value FROM worker_state WHERE key = 'caption_next_allowed_at'").fetchone()
        return _dt(float(row["value"])) if row else None

    def seconds_until_queued_can_start(self, now: datetime) -> float | None:
        """待ちの中で、いちばん早く始められる1本まで、あと何秒か（もう始められるなら 0）。

        始められるのは、その1本の not_before と、字幕 API を次に呼んでよい時刻（字幕をまだ取っていない1本だけ）の
        遅いほう。状態ページの「次の1本まで」と同じ決め方。待ちが無いとき・一時停止中は None。"""
        with self._read() as conn:
            if self._pause_state(conn).paused:
                return None
            allowed = conn.execute("SELECT value FROM worker_state WHERE key = 'caption_next_allowed_at'").fetchone()
            row = conn.execute(
                "SELECT MIN(MAX(not_before, CASE WHEN caption_json IS NOT NULL AND caption_json <> '' THEN 0 ELSE ? END))"
                " AS t FROM jobs WHERE status = ?", (float(allowed["value"]) if allowed else 0.0, JobStatus.QUEUED)).fetchone()
        if row is None or row["t"] is None:
            return None
        return max(0.0, float(row["t"]) - _ts(now))

    def set_caption_next_allowed_at(self, when: datetime) -> None:
        with self._tx() as conn:
            self._write_caption_next_allowed(conn, when)

    @staticmethod
    def _write_caption_next_allowed(conn: sqlite3.Connection, when: datetime) -> None:
        conn.execute("INSERT INTO worker_state (key, value) VALUES ('caption_next_allowed_at', ?)"
                     " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (str(_ts(when)),))

    def pause_state(self) -> PauseState:
        with self._read() as conn:
            return self._pause_state(conn)

    # --- 再起動 ---

    def requeue_interrupted(self, now: datetime) -> int:
        """起動時、処理中のままの1本を失敗に数えず待ちの先頭へ戻す。照合待ちの1本は照合の時刻を残す。"""
        now_ts = _ts(now)
        with self._tx() as conn:
            rows = conn.execute("SELECT * FROM jobs WHERE status = ? ORDER BY queue_pos DESC",
                                (JobStatus.PROCESSING,)).fetchall()
            for row in rows:
                not_before = row["next_check_at"] if row["creation_state"] == CreationState.UNKNOWN else 0
                self._update(conn, row["job_id"], now_ts, status=JobStatus.QUEUED,
                             queue_pos=self._front_pos(conn), not_before=not_before or 0)
        return len(rows)

    # --- 読み出し ---

    def get_jobs(self, job_ids: list[str]) -> list[Job]:
        """指定の job_id をすべて引く（件数の上限は付けず、SQL の変数の数を超えないよう内部で分けて問い合わせる）。"""
        unique = list(dict.fromkeys(job_ids))
        rows: list[sqlite3.Row] = []
        with self._read() as conn:
            for start in range(0, len(unique), _ID_CHUNK):
                chunk = unique[start:start + _ID_CHUNK]
                placeholders = ",".join("?" for _ in chunk)
                rows += conn.execute(f"SELECT * FROM jobs WHERE job_id IN ({placeholders})", tuple(chunk)).fetchall()
        rows.sort(key=lambda r: r["seq"])
        return [self._to_job(row) for row in rows]

    def documents_to_tag(self) -> list[TaggableDocument]:
        """文書 ID のあるすべての1本を、状態にかかわらず作った順に返す（読むだけ。設計書001-1 §6-2）。

        処理中・やり直し待ちの1本も入れる。再開すると保存した文書を使って完了するので、札が無いまま残さないため。"""
        with self._read() as conn:
            rows = conn.execute(
                "SELECT job_id, video_id, document_id FROM jobs WHERE document_id IS NOT NULL AND document_id != '' "
                "ORDER BY seq").fetchall()
        return [TaggableDocument(r["job_id"], r["video_id"], r["document_id"]) for r in rows]

    def get_job(self, job_id: str) -> Job:
        with self._read() as conn:
            return self._to_job(self._row(conn, job_id))

    @staticmethod
    def _mark_in(conn: sqlite3.Connection, now: datetime) -> str:
        """今の状態の目印（16桁の16進）。書き込みの通し番号と日本時間の日付から作る（設計書001-2 §5-1）。
        呼び出し元の読み取りトランザクションの中で読む（表示のデータと同じ時点を指すため）。"""
        values = dict(conn.execute("SELECT key, value FROM worker_state WHERE key IN (?, ?)",
                                   (_MARK_SEQ_KEY, _MARK_SALT_KEY)).fetchall())
        day = now.astimezone(_JST).date().isoformat()
        text = f"{values.get(_MARK_SALT_KEY, '')}|{values.get(_MARK_SEQ_KEY, '0')}|{day}"
        return hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]

    def change_mark(self, now: datetime) -> str:
        """今の状態の目印だけを作る（知らせの側）。status_snapshot の目印と同じ作り方。"""
        with self._read() as conn:
            return self._mark_in(conn, now)

    @staticmethod
    def _progress_from_row(row: sqlite3.Row) -> ProcessingProgress:
        """処理中の1本の段階を、今ある列だけで決める（設計書001-2 §5-2。上の行から順に当てはめる）。"""
        attempt = row["last_attempt_at"] if row["last_attempt_at"] is not None else row["updated_at"]

        def latest(*values: float | None) -> float:
            return max(v for v in values if v is not None)

        if row["doc_kind"] in (DocKind.CAPTION_FAILED, DocKind.SUMMARY_FAILED):
            history = _loads(row["failure_history"], [])
            try:
                decided_at = datetime.fromisoformat(history[-1]["at"]).timestamp() if history else None
            except (KeyError, TypeError, ValueError):
                decided_at = None
            if row["doc_kind"] == DocKind.CAPTION_FAILED:
                results = (StepResult.FAILED, StepResult.SKIPPED)
            else:
                results = (StepResult.DONE, StepResult.FAILED)
            stage, started = ProgressStage.DOCUMENT, latest(attempt, decided_at)
        elif not row["caption_json"]:
            stage, started, results = ProgressStage.CAPTION, attempt, (None, None)
        elif not row["summary_json"]:
            # 要約の段階の間に updated_at を変える保存は無い（費用の記録は別の表に足すだけ）。前提が崩れたらここを見直す
            stage, started, results = ProgressStage.SUMMARY, latest(attempt, row["updated_at"]), (StepResult.DONE, None)
        else:
            stage, started = ProgressStage.DOCUMENT, latest(attempt, row["summary_saved_at"])
            results = (StepResult.DONE, StepResult.DONE)
        return ProcessingProgress(stage=stage, stage_started_at=_dt(started), started_at=_dt(attempt),
                                  caption_result=results[0], summary_result=results[1])

    def status_snapshot(self, now: datetime, page: int = 1) -> StatusSnapshot:
        """状態ページ用の一覧と集計（今日・今月・先月・全期間の費用の合計を含む。日と月は日本時間で数える）。
        完了は新しい順に STATUS_PAGE_SIZE 件ずつのページに分け、page ページ目を返す（範囲の外は端のページにそろえる）。

        すべての読み取りを1つの読み取りトランザクションにまとめ、途中で保存が入っても同じ時点の値どうしで数える。
        今月の行は開始と終了（翌月の初め）の時刻で区切って読み、日ごとの額に分けてから、今日と今月をその和として出す
        （今月の合計と日ごとの和が必ず一致し、時計より先の時刻の行が別の日に入らない）。"""
        today_start = datetime.combine(now.astimezone(_JST).date(), datetime.min.time(), tzinfo=_JST)
        month_start = today_start.replace(day=1)
        next_month_start = (month_start + timedelta(days=32)).replace(day=1)
        last_month_start = (month_start - timedelta(days=1)).replace(day=1)
        with self._read() as conn:
            conn.execute("BEGIN")  # 読み取りのスナップショットをそろえる（WAL）
            try:
                counts = dict(conn.execute("SELECT status, COUNT(*) FROM jobs GROUP BY status").fetchall())
                processing = conn.execute("SELECT * FROM jobs WHERE status = ? ORDER BY last_attempt_at DESC LIMIT 1",
                                          (JobStatus.PROCESSING,)).fetchone()
                completed_total = counts.get(JobStatus.COMPLETED, 0)
                page_count = max(1, -(-completed_total // STATUS_PAGE_SIZE))
                page = min(max(1, page), page_count)
                completed = conn.execute(
                    "SELECT * FROM jobs WHERE status = ? ORDER BY completed_at DESC, seq DESC LIMIT ? OFFSET ?",
                    (JobStatus.COMPLETED, STATUS_PAGE_SIZE, (page - 1) * STATUS_PAGE_SIZE)).fetchall()
                failed = conn.execute("SELECT * FROM jobs WHERE status = ? ORDER BY completed_at DESC LIMIT ?",
                                      (JobStatus.FAILED, STATUS_LIST_LIMIT)).fetchall()
                # 失敗した要約の試行も、使用量が返った分は数える
                total = conn.execute("SELECT COALESCE(SUM(cost_usd), 0) FROM summary_costs").fetchone()[0]
                last_month = conn.execute(
                    "SELECT COALESCE(SUM(cost_usd), 0) FROM summary_costs WHERE recorded_at >= ? AND recorded_at < ?",
                    (last_month_start.timestamp(), month_start.timestamp())).fetchone()[0]
                month_rows = conn.execute(
                    "SELECT recorded_at, cost_usd FROM summary_costs WHERE recorded_at >= ? AND recorded_at < ?",
                    (month_start.timestamp(), next_month_start.timestamp())).fetchall()
                # 失敗で確定した1本の費用は、その1本の試行の記録（成功・失敗の試行の両方）を合計する
                failed_ids = [r["job_id"] for r in failed]
                failed_costs = {}
                if failed_ids:
                    marks = ",".join("?" * len(failed_ids))
                    failed_costs = dict(conn.execute(
                        f"SELECT job_id, SUM(cost_usd) FROM summary_costs WHERE job_id IN ({marks}) GROUP BY job_id",
                        failed_ids).fetchall())
                pause = self._pause_state(conn)
                allowed = conn.execute(
                    "SELECT value FROM worker_state WHERE key = 'caption_next_allowed_at'").fetchone()
                # 待ちの中で次に始まる1本：いま始められるものは受付順、まだのものは始められる時刻が早い順
                next_queued = conn.execute(
                    "SELECT not_before, (caption_json IS NOT NULL AND caption_json <> '') AS has_caption FROM jobs"
                    " WHERE status = ? ORDER BY MAX(not_before, ?), queue_pos LIMIT 1",
                    (JobStatus.QUEUED, _ts(now))).fetchone()
                change_mark = self._mark_in(conn, now)  # 表示のデータと同じ読み取りで作る
            finally:
                conn.execute("COMMIT")
        by_day = [0.0] * (next_month_start - month_start).days
        for recorded_at, cost in month_rows:
            day = datetime.fromtimestamp(recorded_at, _JST).day
            by_day[day - 1] += float(cost)
        return StatusSnapshot(
            pause=pause,
            queued_count=counts.get(JobStatus.QUEUED, 0),
            retry_wait_count=counts.get(JobStatus.RETRY_WAIT, 0),
            caption_next_allowed_at=_dt(float(allowed["value"])) if allowed else None,
            next_queued_ready_at=_dt(float(next_queued["not_before"])) if next_queued else None,
            next_queued_has_caption=bool(next_queued["has_caption"]) if next_queued else False,
            processing=self._to_job(processing) if processing else None,
            recent_completed=[self._to_job(r) for r in completed],
            failed=[self._to_job(r) for r in failed],
            cost_today_usd=by_day[today_start.day - 1],
            cost_total_usd=float(total),
            cost_month_usd=sum(by_day),
            cost_last_month_usd=float(last_month),
            month=month_start.month,
            last_month=last_month_start.month,
            cost_by_day=tuple(by_day),
            failed_cost_usd={k: float(v) for k, v in failed_costs.items()},
            completed_total=completed_total,
            page=page,
            page_count=page_count,
            change_mark=change_mark,
            processing_progress=self._progress_from_row(processing) if processing else None,
        )


def _pick_earliest(result: SearchResult) -> tuple[str, list[str]]:
    """作成時刻が一番早いID（同じ時刻ならIDの小さい方）を選び、残りを重複として返す。検索の返す順に左右されない。"""
    def key(found):
        try:
            created = datetime.fromisoformat(found.created_time.replace("Z", "+00:00")).timestamp()
        except (ValueError, AttributeError):
            created = float("inf")
        return (created, found.id)

    ordered = sorted({f.id: f for f in result.files}.values(), key=key)
    return ordered[0].id, [f.id for f in ordered[1:]]
