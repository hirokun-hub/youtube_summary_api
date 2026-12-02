"""設計書001 step 3-2: JobStore（順番・重複・再挑戦・一時停止・段階ごとの保存）。"""

from datetime import datetime, timedelta, timezone

import pytest

from docs_worker.job_store import (
    CheckAction,
    CreationState,
    DocKind,
    FailureOutcome,
    JobStatus,
    JobStore,
    Stage,
    TransientAction,
)
from docs_worker.models import FoundFile, SearchResult

T0 = datetime(2026, 11, 28, 3, 0, 0, tzinfo=timezone.utc)  # 日本時間 12:00


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "worker.db")


def vid(n: int) -> str:
    return f"video{n:06d}"  # 11文字


def add(store, *ns, now=T0):
    return store.add_videos([(vid(n), f"https://youtu.be/{vid(n)}") for n in ns], now)


# --- 重複 ---

def test_js_duplicate_active_jobs_are_merged(store):
    first = add(store, 1)
    second = add(store, 1, 2, 2)
    assert len(first.accepted) == 1
    assert [a["video_id"] for a in second.accepted] == [vid(2)]
    assert len(second.merged) == 2
    assert second.merged[0]["job_id"] == first.accepted[0]["job_id"]
    assert second.queued_count == 2


@pytest.mark.parametrize("make_state", ["processing", "retry_wait"])
def test_js_duplicate_processing_and_retry_wait_are_merged(store, make_state):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    if make_state == "retry_wait":
        store.record_failure(job_id, Stage.CAPTION, {"error_code": "X"}, at(1))
    again = add(store, 1, now=at(2))
    assert again.accepted == [] and again.merged[0]["job_id"] == job_id


def test_js_completed_video_is_created_again(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    store.save_document_id(job_id, "doc1", at(1))
    store.complete(job_id, {}, at(2))
    again = add(store, 1, now=at(3))
    assert len(again.accepted) == 1 and again.accepted[0]["job_id"] != job_id


def test_js_job_id_is_uuid4(store):
    import uuid
    job_id = add(store, 1).accepted[0]["job_id"]
    assert uuid.UUID(job_id).version == 4


# --- 順番 ---

def test_js_queued_first_retry_only_when_queue_empty_and_after_gap(store):
    ids = [a["job_id"] for a in add(store, 1, 2).accepted]
    job = store.claim_next(at(0))
    assert job.job_id == ids[0]
    assert store.record_failure(ids[0], Stage.CAPTION, {"error_code": "X"}, at(5)) == FailureOutcome.RETRY
    # 待ちがあるので待ちが先
    assert store.claim_next(at(70)).job_id == ids[1]
    store.save_document_id(ids[1], "d", at(71))
    store.complete(ids[1], {}, at(72))
    # 待ちが0本。前回の挑戦から1分たつまではやり直さない
    store2_job = store.claim_next(at(64))
    assert store2_job is None
    assert store.claim_next(at(66)).job_id == ids[0]


def test_js_queue_is_fifo(store):
    ids = [a["job_id"] for a in add(store, 1, 2, 3).accepted]
    got = []
    for i in range(3):
        job = store.claim_next(at(i * 60))
        got.append(job.job_id)
        store.save_document_id(job.job_id, f"d{i}", at(i * 60 + 1))
        store.complete(job.job_id, {}, at(i * 60 + 2))
    assert got == ids


# --- 段階ごとの失敗の数え方 ---

def test_js_caption_twice_makes_caption_failed_document(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    assert store.record_failure(job_id, Stage.CAPTION, {"error_code": "TRANSCRIPT_DISABLED"}, at(1)) == FailureOutcome.RETRY
    store.claim_next(at(100))
    outcome = store.record_failure(job_id, Stage.CAPTION, {"error_code": "TRANSCRIPT_DISABLED"}, at(101))
    assert outcome == FailureOutcome.MAKE_FAILURE_DOCUMENT
    job = store.get_job(job_id)
    # 種類は失敗回数と同じ書き込みで保存されている
    assert job.doc_kind == DocKind.CAPTION_FAILED and job.caption_failures == 2
    assert [h["stage"] for h in job.failure_history] == [Stage.CAPTION, Stage.CAPTION]


def test_js_summary_twice_makes_summary_failed_document(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    store.save_caption(job_id, {"title": "t"}, at(1))
    store.record_failure(job_id, Stage.SUMMARY, {"error_code": "E"}, at(2))
    store.claim_next(at(100))
    assert store.record_failure(job_id, Stage.SUMMARY, {"error_code": "E"}, at(101)) == FailureOutcome.MAKE_FAILURE_DOCUMENT
    assert store.get_job(job_id).doc_kind == DocKind.SUMMARY_FAILED


def test_js_caption_once_then_summary_once_is_not_final(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    store.record_failure(job_id, Stage.CAPTION, {"error_code": "E"}, at(1))
    store.claim_next(at(100))
    store.save_caption(job_id, {"title": "t"}, at(101))
    assert store.record_failure(job_id, Stage.SUMMARY, {"error_code": "E"}, at(102)) == FailureOutcome.RETRY
    job = store.get_job(job_id)
    assert job.status == JobStatus.RETRY_WAIT and job.doc_kind is None
    assert job.caption is not None  # 次のやり直しは要約から始められる


def test_js_write_failures_are_not_counted_as_caption_or_summary(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    store.record_failure(job_id, Stage.CREATE, {"error_code": "G400"}, at(1))
    store.claim_next(at(100))
    store.record_failure(job_id, Stage.FINISH, {"error_code": "G400"}, at(101))
    job = store.get_job(job_id)
    assert job.caption_failures == 0 and job.summary_failures == 0
    assert job.create_failures == 1 and job.finish_failures == 1


def test_js_create_twice_is_failed_without_document(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    store.record_failure(job_id, Stage.CREATE, {"error_code": "G403"}, at(1))
    store.claim_next(at(100))
    assert store.record_failure(job_id, Stage.CREATE, {"error_code": "G403"}, at(101)) == FailureOutcome.FAILED_NO_DOCUMENT
    job = store.get_job(job_id)
    assert job.status == JobStatus.FAILED and job.document_missing and job.document_url is None


def test_js_finish_twice_completes_with_layout_failed(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    store.save_document_id(job_id, "doc1", at(1))
    store.record_failure(job_id, Stage.FINISH, {"error_code": "D400"}, at(2))
    store.claim_next(at(100))
    assert store.record_failure(job_id, Stage.FINISH, {"error_code": "D400"}, at(101)) == FailureOutcome.COMPLETED_LAYOUT_FAILED
    job = store.get_job(job_id)
    assert job.status == JobStatus.COMPLETED and job.layout_failed and job.document_url.endswith("/doc1/edit")


# --- 段階ごとの保存と再開 ---

def test_js_stages_are_saved_and_survive_reopen(tmp_path):
    path = tmp_path / "w.db"
    store = JobStore(path)
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    store.save_caption(job_id, {"title": "動画", "transcript": "[00:00:01] a"}, at(1))
    store.save_summary(job_id, {"summary_markdown": "## a"}, {"usage": {"input": 10}, "cost_usd": 0.02, "seconds": 31.5}, at(2))
    store.mark_document_creation_started(job_id, DocKind.SUMMARY, at(3))

    reopened = JobStore(path)
    assert reopened.requeue_interrupted(at(10)) == 1
    job = reopened.claim_next(at(11))
    assert job.job_id == job_id
    assert job.caption["title"] == "動画" and job.summary["summary_markdown"] == "## a"
    assert job.cost_usd == pytest.approx(0.02) and job.summary_seconds == pytest.approx(31.5)
    assert job.creation_state == CreationState.CREATING and job.doc_kind == DocKind.SUMMARY
    # 再起動で失敗回数は増えない
    assert job.caption_failures == job.summary_failures == 0


def test_js_failure_kind_survives_restart(tmp_path):
    path = tmp_path / "w.db"
    store = JobStore(path)
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    store.save_caption(job_id, {"title": "t"}, at(1))
    store.record_failure(job_id, Stage.SUMMARY, {"error_code": "E"}, at(2))
    store.claim_next(at(100))
    store.record_failure(job_id, Stage.SUMMARY, {"error_code": "E"}, at(101))
    reopened = JobStore(path)
    reopened.requeue_interrupted(at(200))
    job = reopened.claim_next(at(201))
    assert job.doc_kind == DocKind.SUMMARY_FAILED and job.summary_failures == 2


def test_js_requeue_interrupted_puts_job_at_front(store):
    ids = [a["job_id"] for a in add(store, 1, 2).accepted]
    store.claim_next(at(0))  # 1本目が処理中
    store.requeue_interrupted(at(5))
    assert store.get_job(ids[0]).status == JobStatus.QUEUED
    assert store.claim_next(at(6)).job_id == ids[0]


# --- 失敗に数えない後回し ---

def test_js_defer_without_counting(store):
    ids = [a["job_id"] for a in add(store, 1, 2).accepted]
    store.claim_next(at(0))
    store.defer_without_counting(ids[0], at(45), at(1))
    job = store.get_job(ids[0])
    assert job.status == JobStatus.QUEUED and job.caption_failures == 0
    assert store.claim_next(at(10)).job_id == ids[1]  # ほかの1本は止めない
    store.save_document_id(ids[1], "d", at(11))
    store.complete(ids[1], {}, at(12))
    assert store.claim_next(at(44)) is None
    assert store.claim_next(at(45)).job_id == ids[0]


# --- 一時的な失敗の待ち時間と上限 ---

def test_js_transient_backoff_and_limit_for_summary(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    waits = []
    now = 0.0
    for i in range(7):
        store.claim_next(at(now))
        outcome = store.record_transient_error(job_id, Stage.SUMMARY, None, at(now))
        assert outcome.action == TransientAction.WAIT
        waits.append(outcome.wait_seconds)
        now += outcome.wait_seconds
    assert waits == [60, 120, 240, 480, 960, 1800, 1800]
    store.claim_next(at(now))
    outcome = store.record_transient_error(job_id, Stage.SUMMARY, None, at(now))
    assert outcome.action == TransientAction.SUMMARY_FAILURE
    # 上限の記録と「要約の失敗1回」は同じ書き込みで保存する（間で止まっても失われない）
    assert outcome.failure_outcome == FailureOutcome.RETRY
    job = store.get_job(job_id)
    assert job.summary_failures == 1 and job.status == JobStatus.RETRY_WAIT


def test_js_transient_uses_retry_after(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    outcome = store.record_transient_error(job_id, Stage.SUMMARY, 17, at(0))
    assert outcome.wait_seconds == 17
    assert store.get_job(job_id).not_before == at(17)


def test_js_transient_does_not_block_others(store):
    ids = [a["job_id"] for a in add(store, 1, 2).accepted]
    store.claim_next(at(0))
    store.record_transient_error(ids[0], Stage.SUMMARY, None, at(0))
    assert store.claim_next(at(1)).job_id == ids[1]


@pytest.mark.parametrize("stage,expected", [
    (Stage.CREATE, TransientAction.PAUSE),
    (Stage.FINISH, TransientAction.COMPLETED_LAYOUT_FAILED),
    (Stage.CAPTION, TransientAction.CAPTION_FAILURE),
])
def test_js_transient_limit_destination_by_stage(store, stage, expected):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    store.save_document_id(job_id, "doc1", at(0)) if stage == Stage.FINISH else None
    outcome = None
    for i in range(8):
        outcome = store.record_transient_error(job_id, stage, 1, at(i * 2))
    assert outcome.action == expected
    job = store.get_job(job_id)
    if stage == Stage.FINISH:
        # 仕上げは一時停止にならず、リンクを残して完了
        assert job.status == JobStatus.COMPLETED and job.layout_failed and job.document_id == "doc1"
        assert store.pause_state().paused is False


def test_js_transient_counter_resets_on_stage_change(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    for i in range(5):
        store.record_transient_error(job_id, Stage.SUMMARY, 1, at(i))
    assert store.record_transient_error(job_id, Stage.CREATE, None, at(10)).wait_seconds == 60


# --- 作成の結果と照合 ---

def _found(*pairs):
    return SearchResult(SearchResult.FOUND, tuple(FoundFile(i, t) for i, t in pairs))


NOT_FOUND = SearchResult(SearchResult.NOT_FOUND)
UNKNOWN = SearchResult(SearchResult.UNKNOWN)


def _unknown_job(store, now=0):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(now))
    store.mark_document_creation_started(job_id, DocKind.SUMMARY, at(now))
    store.record_creation_outcome(job_id, CreationState.UNKNOWN, at(now))
    return job_id


def test_js_creation_unknown_schedule_and_recreate(store):
    job_id = _unknown_job(store)
    job = store.get_job(job_id)
    assert job.creation_state == CreationState.UNKNOWN and job.unknown_since == at(0)
    assert job.next_check_at == at(60)
    assert store.due_creation_checks(at(59)) == []
    assert [j.job_id for j in store.due_creation_checks(at(60))] == [job_id]

    # 1・5・15・30分後
    times = [60, 300, 900, 1800]
    for n, t in enumerate(times, start=1):
        assert store.claim_next(at(t - 1)) is None
        assert store.claim_next(at(t)).job_id == job_id
        outcome = store.record_creation_check(job_id, NOT_FOUND, at(t))
        if n < 4:
            assert outcome.action == CheckAction.WAIT
            assert store.get_job(job_id).check_count == n
        else:
            assert outcome.action == CheckAction.RECREATE
    job = store.get_job(job_id)
    assert job.recreate_allowed and job.recreated


def test_js_creation_check_interval_from_actual_time(tmp_path):
    """止まっていて予定（5分後）を過ぎたら、動き出したあと1回だけ照合し、その実際の時刻から次を予約する。"""
    store = JobStore(tmp_path / "w.db")
    job_id = _unknown_job(store)
    store.claim_next(at(60))
    store.record_creation_check(job_id, NOT_FOUND, at(60))  # 次は 300
    # 300 に止まっていて、480 に動き出した
    reopened = JobStore(tmp_path / "w.db")
    reopened.requeue_interrupted(at(480))
    due = reopened.due_creation_checks(at(480))
    assert [j.job_id for j in due] == [job_id]
    reopened.claim_next(at(480))
    outcome = reopened.record_creation_check(job_id, NOT_FOUND, at(480))
    assert outcome.not_before == at(480 + 600)
    assert reopened.due_creation_checks(at(481)) == []  # 1回だけ


def test_js_creation_check_unknown_not_counted(store):
    job_id = _unknown_job(store)
    store.claim_next(at(60))
    outcome = store.record_creation_check(job_id, UNKNOWN, at(60))
    assert outcome.action == CheckAction.WAIT and outcome.not_before == at(120)
    job = store.get_job(job_id)
    assert job.check_count == 0 and job.next_check_at == at(120)


def test_js_creation_found_picks_earliest_regardless_of_order(store):
    job_id = _unknown_job(store)
    store.claim_next(at(60))
    outcome = store.record_creation_check(job_id, _found(("b", "2026-11-28T03:00:05Z"), ("a", "2026-11-28T03:00:01Z")), at(60))
    assert outcome.action == CheckAction.USE_FOUND and outcome.document_id == "a"
    job = store.get_job(job_id)
    assert job.document_id == "a" and job.duplicate_ids == ["b"]


def test_js_creation_found_same_time_picks_smaller_id(store):
    job_id = _unknown_job(store)
    store.claim_next(at(60))
    outcome = store.record_creation_check(job_id, _found(("z", "2026-11-28T03:00:01Z"), ("m", "2026-11-28T03:00:01Z")), at(60))
    assert outcome.document_id == "m"


def test_js_recreate_unknown_again_resets_check_count(store):
    job_id = _unknown_job(store)
    for t in (60, 300, 900, 1800):
        store.claim_next(at(t))
        store.record_creation_check(job_id, NOT_FOUND, at(t))
    store.record_creation_outcome(job_id, CreationState.UNKNOWN, at(1900))
    job = store.get_job(job_id)
    assert job.check_count == 0 and not job.recreate_allowed and job.next_check_at == at(1960)


def test_js_recreate_allowed_survives_restart(tmp_path):
    store = JobStore(tmp_path / "w.db")
    job_id = _unknown_job(store)
    for t in (60, 300, 900, 1800):
        store.claim_next(at(t))
        store.record_creation_check(job_id, NOT_FOUND, at(t))
    reopened = JobStore(tmp_path / "w.db")
    reopened.requeue_interrupted(at(2000))
    job = reopened.claim_next(at(2000))
    assert job.recreate_allowed and job.creation_state == CreationState.UNKNOWN


def test_js_duplicate_recheck_scheduled_after_recreated_completion(store):
    job_id = _unknown_job(store)
    for t in (60, 300, 900, 1800):
        store.claim_next(at(t))
        store.record_creation_check(job_id, NOT_FOUND, at(t))
    store.record_creation_outcome(job_id, CreationState.CREATED, at(1801), document_id="new")
    store.complete(job_id, {}, at(1802))
    assert store.due_duplicate_checks(at(1802 + 1799)) == []
    assert [j.job_id for j in store.due_duplicate_checks(at(1802 + 1800))] == [job_id]
    added = store.record_duplicate_check(job_id, _found(("old", "2026-11-28T03:00:00Z"), ("new", "2026-11-28T03:30:00Z")), at(3700))
    job = store.get_job(job_id)
    assert added == ["old"]
    assert job.document_id == "new" and job.duplicate_ids == ["old"]  # 保存済みのIDは変えない
    assert store.due_duplicate_checks(at(99999)) == []


# --- 一時停止 ---

def test_js_pause_requeues_front_and_probe_every_interval(store):
    ids = [a["job_id"] for a in add(store, 1, 2).accepted]
    store.claim_next(at(0))
    store.pause("OpenAI の残高・利用上限切れ", at(10), job_id=ids[0])
    job = store.get_job(ids[0])
    assert job.status == JobStatus.QUEUED and job.summary_failures == 0
    assert store.claim_next(at(60)) is None
    assert store.claim_next(at(10 + 1799)) is None
    probe = store.claim_next(at(10 + 1800))
    assert probe.job_id == ids[0] and probe.is_probe
    # 確かめに失敗して止まったままなら、次は30分後
    store.pause("OpenAI の残高・利用上限切れ", at(1811), job_id=ids[0])
    assert store.claim_next(at(1811 + 1799)) is None
    store.resume()
    assert store.pause_state().paused is False
    assert store.claim_next(at(1900)).job_id == ids[0]


def test_js_force_probe_on_startup(store):
    ids = [a["job_id"] for a in add(store, 1).accepted]
    store.claim_next(at(0))
    store.pause("Google の許可切れ", at(1), job_id=ids[0])
    assert store.claim_next(at(2), force_probe=True).job_id == ids[0]


# --- 費用の合計 ---

def test_js_cost_totals_today_and_all(store):
    ids = [a["job_id"] for a in add(store, 1, 2).accepted]
    store.save_summary(ids[0], {}, {"cost_usd": 0.02, "seconds": 1}, T0 - timedelta(days=1))
    store.save_summary(ids[1], {}, {"cost_usd": 0.03, "seconds": 1}, T0)
    snap = store.status_snapshot(T0)
    assert snap.cost_total_usd == pytest.approx(0.05)
    assert snap.cost_today_usd == pytest.approx(0.03)
    assert snap.queued_count == 2


def test_js_sql_injection_like_ids_are_safe(store):
    add(store, 1)
    assert store.get_jobs(["x' OR '1'='1"]) == []


# --- レビュー（youtube:2）の指摘への回帰テスト ---

def test_js_review_a7_get_jobs_beyond_sql_variable_limit(store):
    refs = [(f"{i:011d}", "u") for i in range(1200)]
    ids = [a["job_id"] for a in store.add_videos(refs, T0).accepted]
    jobs = store.get_jobs(ids)
    assert [j.job_id for j in jobs] == ids


def test_js_review_a6_batch_intake_reads_max_once(store):
    add(store, 1)
    statements = []
    original = store._connect

    def traced():
        conn = original()
        conn.set_trace_callback(statements.append)
        return conn

    store._connect = traced
    result = add(store, *range(2, 102))
    assert len(result.accepted) == 100
    assert sum("MAX(queue_pos)" in s for s in statements) == 1
    # 受付順はそのまま
    got = [store.claim_next(at(i)).video_id for i in range(3)]
    assert got == [vid(1), vid(2), vid(3)]


def test_js_review_a3_create_unknown_streak(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    assert store.record_creation_outcome(job_id, CreationState.UNKNOWN, at(0)) == 1
    assert store.record_creation_outcome(job_id, CreationState.UNKNOWN, at(10)) == 2
    store.record_creation_outcome(job_id, CreationState.CREATED, at(20), document_id="d")
    assert store.record_creation_outcome(job_id, CreationState.UNKNOWN, at(30)) == 1


def test_js_review_a5_attempt_costs_today_and_total(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.record_summary_attempt_cost(job_id, {"cost_usd": 0.006}, T0 - timedelta(days=1))
    store.record_summary_attempt_cost(job_id, {"cost_usd": 0.0}, T0)  # 使用量なしは残さない
    store.save_summary(job_id, {}, {"cost_usd": 0.023, "seconds": 1}, T0)
    snap = store.status_snapshot(T0)
    assert snap.cost_total_usd == pytest.approx(0.029) and snap.cost_today_usd == pytest.approx(0.023)


def test_js_cost_this_month_last_month_and_by_day(store):
    """月は日本時間の暦で区切る（11/1 0:00 JST ＝ 10/31 15:00 UTC）。日ごとの費用は今月の分だけ。"""
    ids = [a["job_id"] for a in add(store, 1, 2, 3, 4).accepted]
    jst_nov1 = datetime(2026, 10, 31, 15, 0, tzinfo=timezone.utc)
    store.save_summary(ids[0], {}, {"cost_usd": 0.01, "seconds": 1}, jst_nov1 - timedelta(seconds=1))  # 10/31 23:59 JST
    store.save_summary(ids[1], {}, {"cost_usd": 0.02, "seconds": 1}, jst_nov1)  # 11/1 0:00 JST
    store.save_summary(ids[2], {}, {"cost_usd": 0.04, "seconds": 1}, T0)  # 11/28
    store.save_summary(ids[3], {}, {"cost_usd": 0.08, "seconds": 1}, datetime(2026, 9, 30, 12, tzinfo=timezone.utc))
    snap = store.status_snapshot(T0)
    assert (snap.month, snap.last_month) == (11, 10)
    assert snap.cost_month_usd == pytest.approx(0.06)
    assert snap.cost_last_month_usd == pytest.approx(0.01)
    assert snap.cost_total_usd == pytest.approx(0.15)
    assert len(snap.cost_by_day) == 30
    assert snap.cost_by_day[0] == pytest.approx(0.02) and snap.cost_by_day[27] == pytest.approx(0.04)
    assert sum(snap.cost_by_day) == pytest.approx(0.06)


def test_js_cost_month_rolls_over_year(store):
    snap = store.status_snapshot(datetime(2027, 1, 5, 3, tzinfo=timezone.utc))
    assert (snap.month, snap.last_month, len(snap.cost_by_day)) == (1, 12, 31)


def test_js_cost_snapshot_is_one_read_even_if_a_save_cuts_in(store, monkeypatch):
    """レビュー（Middle 3）：集計の途中で別の接続が費用を保存しても、全期間・今月・今日・日ごとが同じ時点の値でそろう。"""
    import sqlite3 as sq
    ids = [a["job_id"] for a in add(store, 1).accepted]
    store.save_summary(ids[0], {}, {"cost_usd": 0.02, "seconds": 1}, T0)
    original = store._connect

    class CutIn:
        def __init__(self, conn):
            self.conn, self.done = conn, False

        def execute(self, sql, *args):
            if not self.done and "recorded_at >= ? AND recorded_at < ?" in sql:
                self.done = True  # 全期間を読んだあと、今月を読む前に、別の接続が1件保存する
                other = sq.connect(store._db_path, isolation_level=None)
                other.execute("INSERT INTO summary_costs (job_id, succeeded, cost_usd, usage_json, recorded_at)"
                              " VALUES ('x', 1, 0.5, '{}', ?)", (T0.timestamp(),))
                other.close()
            return self.conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.conn, name)

    monkeypatch.setattr(store, "_connect", lambda: CutIn(original()))
    snap = store.status_snapshot(T0)
    monkeypatch.setattr(store, "_connect", original)
    assert snap.cost_total_usd == pytest.approx(0.02)
    assert snap.cost_month_usd == pytest.approx(0.02) == pytest.approx(sum(snap.cost_by_day))
    assert snap.cost_today_usd == pytest.approx(0.02)
    after = store.status_snapshot(T0)  # 次に読めば、割り込んだ1件も全部に入る
    assert after.cost_total_usd == pytest.approx(0.52) and after.cost_month_usd == pytest.approx(0.52)


def test_js_cost_month_boundary_does_not_wrap_next_month_into_day_one(store):
    """レビュー（Middle 3）：時計が 11/30 23:59 JST のとき、12/1 0:00 JST 以降の記録は今月にも 11/1 の棒にも入らない。"""
    ids = [a["job_id"] for a in add(store, 1, 2).accepted]
    now = datetime(2026, 11, 30, 14, 59, tzinfo=timezone.utc)  # 11/30 23:59 JST
    store.save_summary(ids[0], {}, {"cost_usd": 0.01, "seconds": 1}, now)
    store.save_summary(ids[1], {}, {"cost_usd": 0.03, "seconds": 1}, now + timedelta(minutes=2))  # 12/1 0:01 JST
    snap = store.status_snapshot(now)
    assert snap.cost_by_day[0] == 0.0 and snap.cost_by_day[29] == pytest.approx(0.01)
    assert snap.cost_month_usd == pytest.approx(0.01) == pytest.approx(sum(snap.cost_by_day))
    assert snap.cost_today_usd == pytest.approx(0.01)
    nxt = store.status_snapshot(now + timedelta(minutes=5))  # 12/1 になると、12月の分として数える
    assert (nxt.month, nxt.cost_month_usd, nxt.cost_last_month_usd) == (12, pytest.approx(0.03), pytest.approx(0.01))


# --- 設計書001-1 step 2-1：札を足す対象 ---

def _make_failed_document(store, job_id, t):
    assert store.claim_next(at(t)).job_id == job_id
    store.record_failure(job_id, Stage.CAPTION, {"error_code": "E"}, at(t + 1))
    assert store.claim_next(at(t + 100)).job_id == job_id
    assert store.record_failure(job_id, Stage.CAPTION, {"error_code": "E"}, at(t + 101)) \
        == FailureOutcome.MAKE_FAILURE_DOCUMENT
    store.mark_document_creation_started(job_id, DocKind.CAPTION_FAILED, at(t + 102))
    store.save_document_id(job_id, f"fail-{job_id[:4]}", at(t + 103))
    store.complete(job_id, {}, at(t + 104))


def test_js_001_1_documents_to_tag_returns_each_status_and_skips_without_document(tmp_path):
    from docs_worker.job_store import TaggableDocument
    store = JobStore(tmp_path / "w.db")
    # 1本ずつ順に受け付けて状態を作る（作った順 = 受付の順）
    a = add(store, 1).accepted[0]["job_id"]
    _make_failed_document(store, a, 0)                       # 失敗で確定（失敗の文書あり）
    assert store.get_job(a).status == JobStatus.FAILED

    b = add(store, 2, now=at(1000)).accepted[0]["job_id"]
    assert store.claim_next(at(1000)).job_id == b
    store.save_document_id(b, "doc-b", at(1001))
    store.complete(b, {}, at(1002))                         # 完了

    c = add(store, 3, now=at(2000)).accepted[0]["job_id"]
    assert store.claim_next(at(2000)).job_id == c
    store.save_document_id(c, "doc-c", at(2001))
    store.record_failure(c, Stage.FINISH, {"error_code": "D400"}, at(2002))
    assert store.get_job(c).status == JobStatus.RETRY_WAIT  # やり直し待ち

    d = add(store, 4, now=at(3000)).accepted[0]["job_id"]
    assert store.claim_next(at(3000)).job_id == d
    store.save_document_id(d, "doc-d", at(3001))
    assert store.get_job(d).status == JobStatus.PROCESSING  # 処理中

    e = add(store, 5, now=at(3100)).accepted[0]["job_id"]   # 待ち・文書 ID なし（対象にしない）
    f = add(store, 6, now=at(3200)).accepted[0]["job_id"]
    store.claim_next(at(3200))  # e か f を処理中にする（どちらも文書 ID なし）

    got = store.documents_to_tag()
    assert got == [
        TaggableDocument(job_id=a, video_id=vid(1), document_id=f"fail-{a[:4]}"),
        TaggableDocument(job_id=b, video_id=vid(2), document_id="doc-b"),
        TaggableDocument(job_id=c, video_id=vid(3), document_id="doc-c"),
        TaggableDocument(job_id=d, video_id=vid(4), document_id="doc-d"),
    ]
    assert e not in [t.job_id for t in got] and f not in [t.job_id for t in got]


def test_js_001_1_processing_document_stays_after_completion(store):
    """文書 ID のある処理中の1本が、あとで同じ文書 ID で完了しても、対象から外れない。"""
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    store.save_document_id(job_id, "doc1", at(1))
    before = store.documents_to_tag()
    store.complete(job_id, {}, at(2))
    after = store.documents_to_tag()
    assert [t.document_id for t in before] == ["doc1"] == [t.document_id for t in after]
    assert after[0].job_id == job_id and after[0].video_id == vid(1)


def test_js_001_1_documents_to_tag_is_read_only(store):
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(at(0))
    store.save_document_id(job_id, "doc1", at(1))
    snapshot = store.get_job(job_id)
    store.documents_to_tag()
    assert store.get_job(job_id) == snapshot


# --- 設計書001-1 レビュー (A) 指摘3：読むだけで開く ---

def test_js_001_1_read_only_missing_db_is_not_created(tmp_path):
    from docs_worker.job_store import StoreUnavailable
    path = tmp_path / "missing" / "worker.db"
    with pytest.raises(StoreUnavailable):
        JobStore(path, read_only=True)
    assert not path.exists() and not path.parent.exists()


def test_js_001_1_read_only_without_jobs_table(tmp_path):
    import sqlite3
    from docs_worker.job_store import StoreUnavailable
    path = tmp_path / "x.db"
    sqlite3.connect(path).close()
    with pytest.raises(StoreUnavailable):
        JobStore(path, read_only=True)
    conn = sqlite3.connect(path)
    assert conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()[0] == 0  # 表を作っていない
    conn.close()


def test_js_001_1_read_only_reads_and_cannot_write(tmp_path):
    import sqlite3
    path = tmp_path / "worker.db"
    writer = JobStore(path)
    job_id = add(writer, 1).accepted[0]["job_id"]
    writer.claim_next(at(0))
    writer.save_document_id(job_id, "doc1", at(1))
    reader = JobStore(path, read_only=True)
    assert [t.document_id for t in reader.documents_to_tag()] == ["doc1"]
    with pytest.raises(sqlite3.OperationalError):
        add(reader, 2)
