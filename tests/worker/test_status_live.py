"""設計書001-2 step 1・2: 今の状態の目印・処理中の1本の段階（JobStore）と、知らせの入口・CSP・設定・止め方（web・settings・main）。

step 3 以降（ページの表示・埋める script・e2e）は別のテストファイルで確かめる。
"""

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient

from docs_worker import main as worker_main
from docs_worker import web
from docs_worker.job_store import DocKind, JobStatus, JobStore, ProcessingProgress, Stage
from docs_worker.models import CaptionResult, SummaryOutcome
from docs_worker.settings import SECRET_NAMES, SettingsError, load_settings
from docs_worker.web import create_app
from tests.worker.test_job_runner import (
    OK_CAPTION,
    FakeCaption,
    FakeDrive,
    FakeSummarizer,
    Harness,
)

T0 = datetime(2026, 11, 28, 3, 0, 0, tzinfo=timezone.utc)  # 日本時間 11/28 12:00
KEY = "k" * 40
ORIGIN = "https://endoke-pc.tailee48cd.ts.net:8445"
V1 = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
HEX16 = re.compile(r"[0-9a-f]{16}")


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def vid(n: int) -> str:
    return f"video{n:06d}"  # 11文字


def add(store, *ns, now=T0):
    return store.add_videos([(vid(n), f"https://youtu.be/{vid(n)}") for n in ns], now)


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "worker.db")


# =====================================================================
# step 1：今の状態の目印（設計書 §5-1）
# =====================================================================

def test_mark_is_16_hex_and_stable_without_writes(store):
    mark = store.change_mark(T0)
    assert HEX16.fullmatch(mark)
    assert store.change_mark(T0) == mark
    assert store.change_mark(T0 + timedelta(minutes=5)) == mark  # 同じ日の中で時刻が進んでも変わらない
    assert store.status_snapshot(T0).change_mark == mark  # 知らせの側と表示の側で同じ作り方


def _processing_job(store):
    """1本を処理中にして job_id を返す。"""
    (job_id,) = [a["job_id"] for a in add(store, 1).accepted]
    assert store.claim_next(at(5)).job_id == job_id
    return job_id


def test_mark_changes_on_every_kind_of_write(store):
    marks = [store.change_mark(T0)]

    def changed(label):
        mark = store.change_mark(T0)
        assert mark != marks[-1], label
        assert HEX16.fullmatch(mark)
        marks.append(mark)

    (job_id,) = [a["job_id"] for a in add(store, 1).accepted]
    changed("受付")
    store.claim_next(at(5))
    changed("処理中にした")
    store.save_caption(job_id, {"title": "t", "channel_name": "c"}, at(10))
    changed("字幕の保存")
    store.record_summary_attempt_cost(job_id, {"cost_usd": 0.01}, at(11))
    changed("費用の記録")
    store.save_summary(job_id, {"summary_markdown": "x"}, {"cost_usd": 0.02, "seconds": 3}, at(20))
    changed("要約の保存")
    store.mark_document_creation_started(job_id, DocKind.SUMMARY, at(21))
    changed("文書の作成開始")
    store.save_document_id(job_id, "DOC1", at(22))
    changed("文書 ID の保存")
    store.complete(job_id, {"cost_usd": 0.02}, at(23))
    changed("完了")

    (job2,) = [a["job_id"] for a in add(store, 2, now=at(30)).accepted]
    changed("受付（2本目）")
    store.claim_next(at(31))
    changed("処理中にした（2本目）")
    store.record_failure(job2, Stage.CAPTION, {"error_code": "X"}, at(32))
    changed("失敗1回（やり直し待ち）")
    store.claim_next(at(100))
    changed("もう一度処理中にした")
    store.record_failure(job2, Stage.CAPTION, {"error_code": "X"}, at(101))
    changed("失敗2回（失敗文書へ）")
    store.record_failure(job2, Stage.CREATE, {"error_code": "NO_DOC"}, at(102))
    store.record_failure(job2, Stage.CREATE, {"error_code": "NO_DOC"}, at(103))
    changed("失敗で確定")
    store.pause("OpenAI の残高・利用上限切れ", at(110))
    changed("一時停止")
    store.resume()
    changed("再開")


def test_mark_changes_at_japan_midnight_only(store):
    before = datetime(2026, 11, 28, 14, 59, tzinfo=timezone.utc)  # 11/28 23:59 JST
    after = datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc)    # 11/29 0:00 JST
    assert store.change_mark(before) != store.change_mark(after)
    assert store.change_mark(after) == store.change_mark(after + timedelta(hours=23))  # 同じ日の中では同じ
    assert store.status_snapshot(after).change_mark == store.change_mark(after)


def test_mark_changes_when_intake_overtakes_a_completion(store):
    """設計書レビューの指摘1：完了の時刻を先に取ったあとに別の動画の受付が入り、古い時刻で完了を保存しても、目印は変わる。"""
    (job1,) = [a["job_id"] for a in add(store, 1).accepted]
    store.claim_next(at(1))
    completion_time = at(10)  # worker は完了の時刻を先に取る
    add(store, 2, now=at(20))  # その間に受付が入る（受付のほうが新しい時刻を持つ）
    after_intake = store.change_mark(at(20))
    store.complete(job1, {"cost_usd": 0.0}, completion_time)  # 古い時刻で完了を保存する
    assert store.change_mark(at(20)) != after_intake


def test_mark_serial_rolls_back_with_the_transaction(store):
    before = store.change_mark(T0)
    with pytest.raises(RuntimeError):
        with store._tx() as conn:
            conn.execute("INSERT INTO worker_state (key, value) VALUES ('probe', '1')")
            raise RuntimeError("途中で失敗")
    assert store.change_mark(T0) == before  # 書き込みも通し番号も巻き戻る
    with store._tx() as conn:
        conn.execute("INSERT INTO worker_state (key, value) VALUES ('probe', '1')")
    assert store.change_mark(T0) != before


def test_mark_does_not_change_when_a_write_transaction_changes_nothing(store):
    before = store.change_mark(T0)
    assert store.claim_next(at(1)) is None  # 何も取り出さない書き込みの入り口
    assert store.requeue_interrupted(at(2)) == 0
    assert store.change_mark(T0) == before


def test_mark_survives_reopen_and_differs_between_databases(tmp_path):
    first = JobStore(tmp_path / "a.db")
    add(first, 1)
    mark = first.change_mark(T0)
    assert JobStore(tmp_path / "a.db").change_mark(T0) == mark  # 開き直しても同じ
    other = JobStore(tmp_path / "b.db")
    add(other, 1)
    assert other.change_mark(T0) != mark  # 通し番号が同じでも、別の DB は別の目印（推測できない形）


def test_snapshot_mark_points_at_the_same_moment_as_the_display_data(store):
    """表示のデータを読んだあと・目印を作る前に別の保存が割り込んでも、目印は表示と同じ時点を指す。"""
    add(store, 1)
    store.claim_next(at(5))
    mark_before = store.change_mark(T0)
    original = store._connect

    class CutIn:
        def __init__(self, conn):
            self.conn, self.done = conn, False

        def execute(self, sql, *args):
            if not self.done and "ORDER BY last_attempt_at DESC" in sql:
                self.done = True  # 処理中の1本を読んだあと、目印を作る前に、別の接続が1本受け付ける
                JobStore(store._db_path).add_videos([(vid(9), f"https://youtu.be/{vid(9)}")], at(6))
            return self.conn.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(self.conn, name)

    store._connect = lambda: CutIn(original())
    try:
        snap = store.status_snapshot(T0)
    finally:
        store._connect = original
    assert snap.queued_count == 0  # 割り込んだ1本は表示に入っていない
    assert snap.change_mark == mark_before  # 目印も、割り込む前の時点
    assert store.change_mark(T0) != mark_before  # 次に読めば新しい側


# =====================================================================
# step 1：処理中の1本の段階（設計書 §5-2）
# =====================================================================

def test_progress_is_none_without_processing(store):
    add(store, 1)
    assert store.status_snapshot(T0).processing_progress is None


def test_progress_follows_caption_summary_document(store):
    job_id = _processing_job(store)  # 5秒に処理中
    p = store.status_snapshot(at(6)).processing_progress
    assert isinstance(p, ProcessingProgress)
    assert (p.stage, p.stage_started_at, p.started_at) == ("caption", at(5), at(5))
    assert (p.caption_result, p.summary_result) == (None, None)

    store.save_caption(job_id, {"title": "題名", "channel_name": "ch"}, at(30))
    p = store.status_snapshot(at(31)).processing_progress
    assert (p.stage, p.stage_started_at, p.started_at) == ("summary", at(30), at(5))
    assert (p.caption_result, p.summary_result) == ("done", None)

    store.save_summary(job_id, {"summary_markdown": "x"}, {"cost_usd": 0.02, "seconds": 3}, at(100))
    p = store.status_snapshot(at(101)).processing_progress
    assert (p.stage, p.stage_started_at, p.started_at) == ("document", at(100), at(5))
    assert (p.caption_result, p.summary_result) == ("done", "done")


def test_progress_is_immutable(store):
    _processing_job(store)
    p = store.status_snapshot(at(6)).processing_progress
    with pytest.raises(Exception):
        p.stage = "summary"


def test_progress_summary_start_after_retry_is_the_time_it_became_processing(store):
    """やり直し（字幕が前からある1本をもう一度処理中にした）では、要約の開始が処理中にした時刻になる。"""
    job_id = _processing_job(store)
    store.save_caption(job_id, {"title": "題名"}, at(30))
    assert store.record_failure(job_id, Stage.SUMMARY, {"error_code": "X"}, at(40)) == "retry"
    assert store.claim_next(at(200)).job_id == job_id
    p = store.status_snapshot(at(201)).processing_progress
    assert (p.stage, p.stage_started_at, p.started_at) == ("summary", at(200), at(200))
    assert p.caption_result == "done"


def test_progress_summary_start_is_kept_when_a_cost_is_recorded_during_summary(store):
    """§5-2 の前提：要約の段階の間に費用を記録しても、要約の開始時刻（updated_at）は変わらない。"""
    job_id = _processing_job(store)
    store.save_caption(job_id, {"title": "題名"}, at(30))
    store.record_summary_attempt_cost(job_id, {"cost_usd": 0.01}, at(50))
    p = store.status_snapshot(at(60)).processing_progress
    assert (p.stage, p.stage_started_at) == ("summary", at(30))


def test_progress_title_comes_from_failure_metadata_even_when_caption_failed(store):
    """題名の有無は段階と別に決まる。字幕が失敗しても、失敗のときの動画情報に題名があれば出る。"""
    job_id = _processing_job(store)
    assert store.status_snapshot(at(6)).processing.title is None
    store.record_failure(job_id, Stage.CAPTION, {"error_code": "X", "metadata": {"title": "失敗でも分かった題名"}}, at(10))
    store.claim_next(at(100))
    snap = store.status_snapshot(at(101))
    assert snap.processing.title == "失敗でも分かった題名"
    assert snap.processing_progress.stage == "caption"


class _SnapDrive(FakeDrive):
    """文書を作る瞬間（失敗文書の作成中）の状態ページの読み取りを残す偽の Google。"""

    def __init__(self):
        super().__init__()
        self.harness = None
        self.seen = []

    def create_document(self, draft, job_id):
        snap = self.harness.store.status_snapshot(self.harness.clock_now)
        self.seen.append(snap)
        return super().create_document(draft, job_id)


def test_progress_while_making_caption_failed_document(tmp_path):
    """字幕が2回失敗して失敗文書を作っている間は、字幕・要約は空のままでも段階は「文書」。"""
    drive = _SnapDrive()
    failed = CaptionResult(CaptionResult.FAILED, payload={"title": "字幕なし動画", "channel_name": "ch"},
                           error_code="TRANSCRIPT_DISABLED")

    class SlowCaption(FakeCaption):
        def fetch(self, video_id):
            result = super().fetch(video_id)
            if len(self.calls) == 2:
                h.clock_now = h.clock_now + timedelta(seconds=9)  # 2回目の失敗の応答に9秒かかった
            return result

    h = Harness(tmp_path, caption=SlowCaption(failed, failed), drive=drive)
    drive.harness = h
    (job_id,) = h.add("aaaaaaaaaaa")
    h.run(0)
    h.run(61)
    (snap,) = drive.seen
    p = snap.processing_progress
    assert h.job(job_id).doc_kind == DocKind.CAPTION_FAILED
    assert p.stage == "document"
    assert (p.caption_result, p.summary_result) == ("failed", "skipped")
    # 失敗文書を作ると決まった時刻（応答のあとの 61+9 秒）と、処理中にした時刻（61 秒）の遅い方
    assert p.stage_started_at == at(70) and p.started_at == at(61)
    assert snap.processing.title == "字幕なし動画"  # 字幕が失敗しても題名が分かる


def test_progress_while_making_summary_failed_document(tmp_path):
    drive = _SnapDrive()
    failed = SummaryOutcome(SummaryOutcome.FAILED, error_code="OPENAI_400")
    h = Harness(tmp_path, summarizer=FakeSummarizer(failed, failed), drive=drive)
    drive.harness = h
    h.add("aaaaaaaaaaa")
    h.run(0)
    h.run(61)
    (snap,) = drive.seen
    p = snap.processing_progress
    assert p.stage == "document"
    assert (p.caption_result, p.summary_result) == ("done", "failed")
    assert p.stage_started_at == at(61) and p.started_at == at(61)
    assert snap.processing.title == "動画タイトル"


def test_progress_normal_document_stage_through_the_runner(tmp_path):
    drive = _SnapDrive()
    h = Harness(tmp_path, drive=drive)
    drive.harness = h
    h.add("aaaaaaaaaaa")
    h.run(0)
    (snap,) = drive.seen
    p = snap.processing_progress
    assert (p.stage, p.caption_result, p.summary_result) == ("document", "done", "done")


# =====================================================================
# step 2：設定 STATUS_PAGE_ORIGIN（設計書 §6-2 settings）
# =====================================================================

def _secrets(tmp_path):
    for name in SECRET_NAMES:
        (tmp_path / name).write_text("x" * 40, encoding="utf-8")
    return tmp_path


@pytest.mark.parametrize("value", [
    "https://endoke-pc.tailee48cd.ts.net:8445",
    "http://100.101.102.103:8460",
    "http://127.0.0.1:8460",
    "https://example.ts.net",
])
def test_settings_accepts_status_page_origin(tmp_path, value):
    s = load_settings(env={"STATUS_PAGE_ORIGIN": value}, secrets_dir=_secrets(tmp_path))
    assert s.status_page_origin == value


def test_create_app_rejects_a_malformed_origin_too(store):
    with pytest.raises(SettingsError):
        create_app(store, KEY, 155.0, status_page_origin="http://256.256.256.256:8460")


def test_main_exits_2_and_does_not_listen_for_an_invalid_origin(tmp_path, monkeypatch, caplog):
    monkeypatch.setenv("WORKER_SECRETS_PATH", str(_secrets(tmp_path)))
    monkeypatch.setenv("WORKER_DB_PATH", str(tmp_path / "w.db"))
    monkeypatch.setenv("STATUS_PAGE_ORIGIN", "http://256.256.256.256:8460")
    started = []
    monkeypatch.setattr(worker_main._WorkerServer, "run", lambda self: started.append(True))
    assert worker_main.main() == 2
    assert not started
    assert "STATUS_PAGE_ORIGIN" in caplog.text


@pytest.mark.parametrize("value", ["", None])
def test_settings_status_page_origin_empty_means_off(tmp_path, value):
    env = {} if value is None else {"STATUS_PAGE_ORIGIN": value}
    assert load_settings(env=env, secrets_dir=_secrets(tmp_path)).status_page_origin == ""


@pytest.mark.parametrize("value", [
    "https://example.ts.net:8445/", "https://example.ts.net/path", "https://example.ts.net:8445?x=1",
    "https://*.ts.net", "https://example.ts.net;", "https://example'.ts.net", "https://example.ts.net :8445",
    "https://example.ts.net 'unsafe-inline'", "ftp://example.ts.net", "example.ts.net:8445", "https://",
    "https://example.ts.net:", "https://example.ts.net:99999999", "https://exa mple.ts.net", "https://example.ts.net\n",
    "https://user@example.ts.net", "javascript:alert(1)",
    # レビュー（Middle 3）：形は合っていても、ホストやポートとして使えない値
    "http://256.256.256.256:8460", "http://1.2.3:80", "http://1.2.3.4.5:80", "http://999.1.1.1",
    "https://a..b:80", "https://.example.ts.net", "https://example.ts.net.:80", "https://-a.example:80",
    "https://a-.example:80", "http://host:0", "http://host:65536", "http://" + "a" * 64 + ".example:80",
    "http://" + ".".join(["abcdefghi"] * 30),
])
def test_settings_rejects_malformed_status_page_origin(tmp_path, value):
    with pytest.raises(SettingsError) as error:
        load_settings(env={"STATUS_PAGE_ORIGIN": value}, secrets_dir=_secrets(tmp_path))
    assert "STATUS_PAGE_ORIGIN" in str(error.value)


# =====================================================================
# step 2：CSP・知らせの入口・画面の入れ替え用の入口（設計書 §6-2 web・§6-3）
# =====================================================================

OLD_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src https://i.ytimg.com; "
           "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")


def _app(store, origin=ORIGIN, clock=None):
    return create_app(store, KEY, 155.0, clock=clock or (lambda: T0), status_page_origin=origin)


def _csp(response) -> dict[str, list[str]]:
    result = {}
    for part in response.headers["content-security-policy"].split(";"):
        tokens = part.split()
        if tokens:
            result[tokens[0]] = tokens[1:]
    return result


def _script_hash(html: str) -> str:
    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    assert len(scripts) == 1, "ページに埋める script は1つだけ"
    return "'sha256-" + base64.b64encode(hashlib.sha256(scripts[0].encode("utf-8")).digest()).decode() + "'"


def test_csp_with_origin_allows_only_the_embedded_script_hash_and_two_paths(store):
    client = TestClient(_app(store))
    res = client.get("/")
    csp = _csp(res)
    assert csp["script-src"] == [_script_hash(res.text)]  # 埋めた script の中身のハッシュだけ
    assert csp["connect-src"] == [f"{ORIGIN}/api/v1/status/events", f"{ORIGIN}/api/v1/status/page"]
    assert not any(token.endswith("/") for token in csp["connect-src"])  # 末尾が / の道は「その下の全部」に合う
    for name, expected in {"default-src": ["'none'"], "img-src": ["https://i.ytimg.com"], "base-uri": ["'none'"],
                           "form-action": ["'none'"], "frame-ancestors": ["'none'"],
                           "style-src": ["'unsafe-inline'"]}.items():
        assert csp[name] == expected
    assert "'unsafe-inline'" not in csp["script-src"] and "'unsafe-hashes'" not in csp["script-src"]


def test_csp_hash_matches_every_status_page_and_the_swap_endpoint(store):
    client = TestClient(_app(store))
    for path in ("/", "/?page=2", "/api/v1/status/page"):
        res = client.get(path)
        assert res.status_code == 200
        assert _csp(res)["script-src"] == [_script_hash(res.text)], path


def test_csp_script_is_not_forged_by_a_title(store):
    """題名に <script> を仕込んでも、埋めた script は1つだけで、エスケープされる（ハッシュに合わない script は動かない）。"""
    (job_id,) = [a["job_id"] for a in add(store, 1).accepted]
    store.claim_next(at(1))
    store.save_caption(job_id, {"title": "<script>window.__pwned=1</script>", "channel_name": "c"}, at(2))
    res = TestClient(_app(store)).get("/")
    assert "<script>window.__pwned=1</script>" not in res.text
    assert "&lt;script&gt;window.__pwned=1&lt;/script&gt;" in res.text
    assert _csp(res)["script-src"] == [_script_hash(res.text)]


def test_csp_without_origin_is_exactly_the_old_header(store):
    client = TestClient(_app(store, origin=""))
    res = client.get("/")
    assert res.headers["content-security-policy"] == OLD_CSP
    assert "script-src" not in OLD_CSP and "connect-src" not in OLD_CSP
    assert "<script" not in res.text
    assert 'http-equiv="refresh" content="60"' in res.text  # 今までどおり60秒ごとの読み直し


def test_every_response_carries_the_same_security_headers(store):
    client = TestClient(_app(store))
    for res in (client.get("/"), client.get("/healthz"), client.post("/api/v1/jobs", json={"url": V1})):
        assert res.headers["content-security-policy"].startswith("default-src 'none'")
        assert res.headers["x-content-type-options"] == "nosniff"
        assert res.headers["referrer-policy"] == "no-referrer"
        assert res.headers["cache-control"] == "no-store"


def test_page_endpoint_returns_the_same_html_and_headers_as_first_page(store):
    add(store, 1)
    client = TestClient(_app(store))
    first, swap = client.get("/"), client.get("/api/v1/status/page")
    assert swap.status_code == 200 and swap.headers["content-type"].startswith("text/html")
    assert swap.text == first.text
    for name in ("content-security-policy", "x-content-type-options", "referrer-policy", "cache-control"):
        assert swap.headers[name] == first.headers[name]


def test_page_endpoint_ignores_a_page_parameter(store):
    client = TestClient(_app(store))
    assert client.get("/api/v1/status/page?page=2").text == client.get("/api/v1/status/page").text


def test_page_and_events_endpoints_are_404_without_origin(store):
    client = TestClient(_app(store, origin=""))
    assert client.get("/api/v1/status/page").status_code == 404
    assert client.get("/api/v1/status/events").status_code == 404


def test_status_endpoints_need_no_key(store):
    app = _app(store)
    client = TestClient(app)
    assert client.get("/api/v1/status/page").status_code == 200  # 鍵なしで読める（状態ページと同じ）
    app.state.status_event_slots.active = web.MAX_STATUS_STREAMS  # 満枠にして、終わる応答（503）で確かめる
    assert client.get("/api/v1/status/events").status_code == 503  # 401 ではない


def test_events_over_capacity_is_503_with_short_json(store):
    app = _app(store)
    app.state.status_event_slots.active = web.MAX_STATUS_STREAMS
    res = TestClient(app).get("/api/v1/status/events")
    assert res.status_code == 503
    assert set(res.json()) == {"detail"}
    assert res.headers["content-security-policy"].startswith("default-src 'none'")
    assert app.state.status_event_slots.active == web.MAX_STATUS_STREAMS  # 断った分は枠を取らず、返さない


# --- 知らせの流れ（ASGI を直接動かす。TestClient は終わらない応答をためてしまうため） ---

class Stream:
    """1本の知らせの接続の代わり。ASGI の呼び出しをそのまま動かす。"""

    def __init__(self, app, path="/api/v1/status/events", fail_first_send=False, disconnected=False):
        self.app, self.path = app, path
        self.inbox: asyncio.Queue = asyncio.Queue()
        self.outbox: asyncio.Queue = asyncio.Queue()
        self.fail_first_send = fail_first_send
        self.sent = 0
        self.task = None
        if disconnected:
            self.inbox.put_nowait({"type": "http.disconnect"})
        else:
            self.inbox.put_nowait({"type": "http.request", "body": b"", "more_body": False})

    async def _receive(self):
        return await self.inbox.get()

    async def _send(self, message):
        self.sent += 1
        if self.fail_first_send and self.sent == 1:
            raise OSError("接続が切れました")
        await self.outbox.put(message)

    def open(self):
        scope = {"type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
                 "method": "GET", "path": self.path, "raw_path": self.path.encode(), "query_string": b"",
                 "headers": [(b"host", b"testserver")], "scheme": "http", "server": ("testserver", 80),
                 "client": ("127.0.0.1", 1234), "root_path": ""}
        self.task = asyncio.create_task(self.app(scope, self._receive, self._send))
        return self

    async def next(self, timeout=3.0):
        return await asyncio.wait_for(self.outbox.get(), timeout)

    async def start(self):
        message = await self.next()
        assert message["type"] == "http.response.start"
        return message["status"], {k.decode().lower(): v.decode() for k, v in message["headers"]}

    async def event(self, timeout=3.0) -> bytes:
        message = await self.next(timeout)
        assert message["type"] == "http.response.body"
        return message["body"]

    async def close(self):
        self.inbox.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(self.task, 3.0)


def _mark_of(body: bytes) -> str:
    match = re.fullmatch(rb"event: mark\ndata: ([0-9a-f]{16})\n\n", body)
    assert match, body
    return match.group(1).decode()


@pytest.fixture
def fast_stream(monkeypatch):
    monkeypatch.setattr(web, "STATUS_EVENT_POLL_SECONDS", 0.05)
    monkeypatch.setattr(web, "STATUS_EVENT_KEEPALIVE_SECONDS", 0.4)


def test_events_first_message_is_only_a_mark_with_the_right_headers(store, fast_stream):
    add(store, 1)
    app = _app(store)

    async def scenario():
        stream = Stream(app).open()
        status, headers = await stream.start()
        assert status == 200
        assert headers["content-type"].startswith("text/event-stream")
        assert headers["cache-control"] == "no-store"
        assert headers["x-accel-buffering"] == "no"
        assert headers["content-security-policy"].startswith("default-src 'none'")
        first = _mark_of(await stream.event())
        assert first == store.change_mark(T0)
        await stream.close()

    asyncio.run(scenario())
    assert app.state.status_event_slots.active == 0


def test_events_send_a_new_mark_when_something_changes_and_keepalive_otherwise(store, fast_stream):
    app = _app(store)

    async def scenario():
        stream = Stream(app).open()
        await stream.start()
        first = _mark_of(await stream.event())
        add(store, 1)  # 変化
        second = _mark_of(await stream.event())
        assert second != first and second == store.change_mark(T0)
        third = _mark_of(await stream.event())  # 変化が無くても、生存確認として同じ目印が届く
        assert third == second
        await stream.close()

    asyncio.run(scenario())


def test_events_contain_only_marks_never_titles_or_costs(store, fast_stream):
    (job_id,) = [a["job_id"] for a in add(store, 1).accepted]
    store.claim_next(at(1))
    store.save_caption(job_id, {"title": "秘密の題名SECRET", "channel_name": "秘密のチャンネル"}, at(2))
    store.save_summary(job_id, {}, {"cost_usd": 12.3456, "seconds": 3}, at(3))
    app = _app(store)

    async def scenario():
        stream = Stream(app).open()
        await stream.start()
        for _ in range(4):
            body = await stream.event()
            _mark_of(body)  # event: mark と16桁の16進だけ
            assert b"SECRET" not in body and b"12.3" not in body
        await stream.close()

    asyncio.run(scenario())


def test_events_mark_changes_when_the_clock_crosses_japan_midnight(store, fast_stream):
    now = {"t": datetime(2026, 11, 28, 14, 59, tzinfo=timezone.utc)}
    app = _app(store, clock=lambda: now["t"])

    async def scenario():
        stream = Stream(app).open()
        await stream.start()
        first = _mark_of(await stream.event())
        now["t"] = datetime(2026, 11, 28, 15, 0, 1, tzinfo=timezone.utc)
        assert _mark_of(await stream.event()) != first
        await stream.close()

    asyncio.run(scenario())


def test_events_allow_ten_and_refuse_the_eleventh_then_return_the_slot(store, fast_stream):
    app = _app(store)

    async def scenario():
        streams = [Stream(app).open() for _ in range(web.MAX_STATUS_STREAMS)]
        for s in streams:
            assert (await s.start())[0] == 200
            _mark_of(await s.event())
        assert app.state.status_event_slots.active == web.MAX_STATUS_STREAMS
        eleventh = Stream(app).open()
        status, _ = await eleventh.start()
        assert status == 503
        await asyncio.wait_for(eleventh.task, 3.0)  # 断った応答は、すぐ終わる
        assert app.state.status_event_slots.active == web.MAX_STATUS_STREAMS
        await streams[0].close()  # 1本切ると枠が戻る
        assert app.state.status_event_slots.active == web.MAX_STATUS_STREAMS - 1
        again = Stream(app).open()
        assert (await again.start())[0] == 200
        for s in streams[1:] + [again]:
            await s.close()

    asyncio.run(scenario())
    assert app.state.status_event_slots.active == 0


def test_events_slot_returns_when_the_client_vanishes_without_a_disconnect_message_to_the_sender(store, fast_stream):
    """送る側が切断に気づかなくても（uvicorn は切断後の send を黙って捨てる）、確かめの間隔で相手が切れたことに気づいて抜ける。"""
    app = _app(store)

    async def scenario():
        stream = Stream(app).open()
        await stream.start()
        await stream.event()
        stream.inbox.put_nowait({"type": "http.disconnect"})
        await asyncio.wait_for(stream.task, 3.0)

    asyncio.run(scenario())
    assert app.state.status_event_slots.active == 0


def test_events_slot_returns_when_the_first_send_fails(store, fast_stream):
    """設計書レビューの指摘4：本文を一度も流し始められなくても、枠は戻る（応答全体の try/finally）。"""
    app = _app(store)

    async def scenario():
        stream = Stream(app, fail_first_send=True).open()
        with pytest.raises(OSError):
            await asyncio.wait_for(stream.task, 3.0)

    asyncio.run(scenario())
    assert app.state.status_event_slots.active == 0


def test_events_slot_returns_when_disconnect_arrives_before_the_stream_starts(store, fast_stream):
    app = _app(store)

    async def scenario():
        stream = Stream(app, disconnected=True).open()
        await asyncio.wait_for(stream.task, 3.0)

    asyncio.run(scenario())
    assert app.state.status_event_slots.active == 0


def test_events_slot_returns_when_the_server_cancels_the_stream(store, fast_stream):
    """worker を止めるとき、uvicorn は開いている知らせの処理を取り消す。そのときも枠は戻る。"""
    app = _app(store)

    async def scenario():
        stream = Stream(app).open()
        await stream.start()
        await stream.event()
        stream.task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await stream.task

    asyncio.run(scenario())
    assert app.state.status_event_slots.active == 0


def test_events_close_by_themselves_when_the_worker_starts_shutting_down(store, fast_stream):
    """止めるとき、知らせは自分で閉じる（uvicorn の打ち切りの時間を、処理中の受付から奪わない）。"""
    app = _app(store)

    async def scenario():
        stream = Stream(app).open()
        await stream.start()
        await stream.event()
        app.state.shutting_down.set()
        last = await stream.event(timeout=2.0)
        assert last == b""  # 終わりの合図（これで uvicorn は接続を閉じられる）
        await asyncio.wait_for(stream.task, 2.0)
        refused = Stream(app).open()  # 止め始めたあとに来た接続は、枠を取らずに断る
        assert (await refused.start())[0] == 503
        await asyncio.wait_for(refused.task, 2.0)

    asyncio.run(scenario())
    assert app.state.status_event_slots.active == 0


def test_events_503_when_the_first_mark_cannot_be_read_and_no_slot_is_kept(store, monkeypatch, fast_stream):
    app = _app(store)

    def broken(now):
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(store, "change_mark", broken)

    async def scenario():
        stream = Stream(app).open()
        status, _ = await stream.start()
        assert status == 503
        await asyncio.wait_for(stream.task, 3.0)

    asyncio.run(scenario())
    assert app.state.status_event_slots.active == 0


def test_events_keep_running_when_a_later_read_fails(store, monkeypatch, fast_stream):
    app = _app(store)
    real = store.change_mark
    calls = {"n": 0}

    def flaky(now):
        calls["n"] += 1
        if calls["n"] == 2:
            raise sqlite3.OperationalError("database is locked")
        return real(now)

    monkeypatch.setattr(store, "change_mark", flaky)

    async def scenario():
        stream = Stream(app).open()
        await stream.start()
        first = _mark_of(await stream.event())
        assert _mark_of(await stream.event()) == first  # 読めなかった回を飛ばして、次の確かめで生存確認が届く
        await stream.close()

    asyncio.run(scenario())


# =====================================================================
# step 2：止め方（設計書 §6-2 止め方）
# =====================================================================

class _FakeRunner:
    def __init__(self):
        self.stopped = threading.Event()
        self.order = []

    def stop(self):
        self.order.append("stop")
        self.stopped.set()


def test_shutdown_lifespan_stops_runner_and_waits_for_the_pacer_thread(store):
    runner = _FakeRunner()

    def pacer_body():
        runner.stopped.wait(5)  # 順番係は stop を呼ばれるまで動き続け、呼ばれたら終わる
        runner.order.append("pacer-exit")

    app = create_app(store, KEY, 155.0, clock=lambda: T0, status_page_origin=ORIGIN,
                     lifespan=worker_main.worker_lifespan(runner))
    app.state.pacer = threading.Thread(target=pacer_body, name="pacer", daemon=True)
    app.state.pacer.start()
    with TestClient(app) as client:
        assert client.get("/healthz").status_code == 200
        assert not runner.stopped.is_set()  # 動いている間は止めない
    assert runner.stopped.is_set()  # アプリの終了処理で止める
    assert not app.state.pacer.is_alive()  # 順番係の終わりまで待つ
    assert runner.order == ["stop", "pacer-exit"]


def test_main_build_wires_the_shutdown_lifespan_and_origin(tmp_path):
    settings = load_settings(env={"WORKER_DB_PATH": str(tmp_path / "w.db"), "STATUS_PAGE_ORIGIN": ORIGIN},
                             secrets_dir=_secrets(tmp_path))
    store, runner, app = worker_main.build(settings)
    assert isinstance(app.state.pacer, threading.Thread) and not app.state.pacer.is_alive()
    paths = {route.path for route in app.routes}
    assert {"/api/v1/status/events", "/api/v1/status/page"} <= paths
    stopped = []
    runner.stop = lambda: stopped.append(True)  # 偽の stop に差し替えて、終了処理が呼ぶことを確かめる
    with TestClient(app):
        assert not stopped
    assert stopped == [True]


def test_main_runs_uvicorn_with_a_graceful_shutdown_that_fits_in_the_stop_grace(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKER_SECRETS_PATH", str(_secrets(tmp_path)))
    monkeypatch.setenv("WORKER_DB_PATH", str(tmp_path / "w.db"))
    seen = {}
    fake_app = SimpleNamespace(state=SimpleNamespace(pacer=threading.Thread(target=lambda: None),
                                                     shutting_down=threading.Event()))
    monkeypatch.setattr(worker_main, "build", lambda settings: (None, SimpleNamespace(run_forever=lambda: None, request_stop=lambda: None), fake_app))
    monkeypatch.setattr(worker_main._WorkerServer, "run", lambda self: seen.update(config=self.config, server=self))
    assert worker_main.main() == 0
    assert seen["config"].timeout_graceful_shutdown == worker_main.GRACEFUL_SHUTDOWN_SECONDS
    assert seen["config"].app is fake_app
    # Compose の停止の猶予（既定10秒）に、受付の待ち＋処理ループの待ちが収まる
    assert worker_main.GRACEFUL_SHUTDOWN_SECONDS + worker_main.PACER_JOIN_SECONDS < 10


def test_server_signal_marks_shutdown_before_uvicorn_starts_closing(tmp_path):
    """SIGTERM を受けたら、uvicorn が止め始める前に、開いている知らせへ「終わる」合図を出す。"""
    import uvicorn
    flag = threading.Event()
    server = worker_main._WorkerServer(uvicorn.Config(lambda *a: None), flag)
    server.handle_exit(signal.SIGTERM, None)
    assert flag.is_set() and server.should_exit


def test_shutdown_lifespan_warns_instead_of_claiming_stopped_when_the_loop_is_still_busy(store, monkeypatch, caplog):
    """レビュー（Middle 2）：待っても処理ループが終わらないときは、止めたと記録しない（処理の途中で打ち切られる）。"""
    monkeypatch.setattr(worker_main, "PACER_JOIN_SECONDS", 0.2)
    runner = _FakeRunner()
    release = threading.Event()
    app = create_app(store, KEY, 155.0, lifespan=worker_main.worker_lifespan(runner))
    app.state.pacer = threading.Thread(target=release.wait, args=(5,), daemon=True)  # 外部 API の応答待ちの代わり
    app.state.pacer.start()
    with caplog.at_level(logging.INFO, logger="docs_worker"):
        with TestClient(app):
            pass
    release.set()
    assert runner.stopped.is_set()
    assert "処理ループを止めました" not in caplog.text
    assert any(r.levelno == logging.WARNING and "処理の途中" in r.getMessage() for r in caplog.records)


def test_shutdown_lifespan_logs_stopped_when_the_loop_finished(store, caplog):
    runner = _FakeRunner()
    app = create_app(store, KEY, 155.0, lifespan=worker_main.worker_lifespan(runner))
    app.state.pacer = threading.Thread(target=lambda: runner.stopped.wait(5), daemon=True)
    app.state.pacer.start()
    with caplog.at_level(logging.INFO, logger="docs_worker"):
        with TestClient(app):
            pass
    assert "処理ループを止めました" in caplog.text


# --- 止めるときに、受付と知らせがどうなるか（本物のプロセスと uvicorn で確かめる） ---

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _start_worker(tmp_path, port, pacer_interval="3600"):
    secrets = tmp_path / "secrets"
    secrets.mkdir()
    for name in SECRET_NAMES:
        (secrets / name).write_text("7" * 40, encoding="utf-8")
    env = dict(os.environ, WORKER_SECRETS_PATH=str(secrets), WORKER_DB_PATH=str(tmp_path / "w.db"),
               WORKER_HOST="127.0.0.1", WORKER_PORT=str(port), STATUS_PAGE_ORIGIN=f"http://127.0.0.1:{port}",
               PACER_INTERVAL_SECONDS=pacer_interval)
    proc = subprocess.Popen([sys.executable, "-m", "docs_worker.main"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
            return proc
        except Exception:
            time.sleep(0.1)
    proc.kill()
    raise AssertionError("worker が起動しませんでした")


def test_sigterm_lets_an_intake_waiting_on_a_write_lock_finish_and_closes_streams_quickly(tmp_path):
    """レビュー（Middle 1）：知らせを開いたまま受付が書き込みロックで待っているときに SIGTERM を送り、
    約4秒後にロックを解放しても、受付は 202 で保存され、10秒以内に終わる。知らせは受付を待たせずに、すぐ閉じる。"""
    port = _free_port()
    proc = _start_worker(tmp_path, port)
    db = str(tmp_path / "w.db")
    stream = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/status/events", timeout=10)
    assert stream.readline().startswith(b"event: mark")
    lock = sqlite3.connect(db, isolation_level=None)
    lock.execute("BEGIN IMMEDIATE")
    result = {}

    def intake():
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/v1/jobs", data=json.dumps({"url": V1}).encode(),
            headers={"X-API-KEY": "7" * 40, "Content-Type": "application/json"})
        try:
            result["code"] = urllib.request.urlopen(request, timeout=20).status
        except urllib.error.HTTPError as error:
            result["code"] = error.code

    thread = threading.Thread(target=intake)
    thread.start()
    time.sleep(0.5)
    started = time.monotonic()
    proc.send_signal(signal.SIGTERM)
    closed_at = None
    try:
        while True:  # 知らせは、受付の待ちを待たずに、すぐ終わる
            if stream.readline() == b"":
                closed_at = time.monotonic() - started
                break
    except Exception:
        closed_at = time.monotonic() - started
    time.sleep(max(0.0, 4.0 - (time.monotonic() - started)))
    lock.execute("COMMIT")
    lock.close()
    thread.join(15)
    try:
        proc.wait(15)
    except subprocess.TimeoutExpired:
        proc.kill()
        pytest.fail("10秒以内に終わりませんでした")
    elapsed = time.monotonic() - started
    assert closed_at is not None and closed_at < 2.5, closed_at
    assert result.get("code") == 202, result
    assert sqlite3.connect(db).execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 1
    assert elapsed < 10, elapsed
    assert proc.returncode in (-signal.SIGTERM, 0, 2)


# =====================================================================
# step 3：ページの表示と埋める script（設計書 §5-3・§5-4・§6-2。ブラウザなし）
# =====================================================================

def _complete_many(store, count):
    """完了を count 本作る（ページ分けの確かめ用）。"""
    for n in range(100, 100 + count):
        (job_id,) = [a["job_id"] for a in add(store, n).accepted]
        store.claim_next(at(1))
        store.save_caption(job_id, {"title": f"完了{n}", "channel_name": "c"}, at(2))
        store.save_summary(job_id, {"summary_markdown": "x"}, {"cost_usd": 0.01, "seconds": 3}, at(3))
        store.mark_document_creation_started(job_id, DocKind.SUMMARY, at(4))
        store.save_document_id(job_id, f"DOC{n}", at(5))
        store.complete(job_id, {"cost_usd": 0.01}, at(6))


def _main_tag(html: str) -> str:
    return re.search(r"<main[^>]*>", html).group(0)


def _page(store, path="/", now=None, origin=ORIGIN) -> str:
    res = TestClient(_app(store, origin=origin, clock=(lambda: now) if now else None)).get(path)
    assert res.status_code == 200
    return res.text


def test_first_page_main_carries_mark_and_server_time(store):
    add(store, 1)
    html = _page(store)
    tag = _main_tag(html)
    assert f'data-mark="{store.change_mark(T0)}"' in tag
    assert f'data-now="{int(T0.timestamp() * 1000)}"' in tag
    assert "<body>" in html  # 目印は <body> ではなく <main> に付ける（画面の入れ替えで <main> ごと新しくなる）


def test_first_page_has_noscript_refresh_and_no_plain_meta_refresh(store):
    html = _page(store)
    assert '<noscript><meta http-equiv="refresh" content="60;url=/"></noscript>' in html
    assert html.count('http-equiv="refresh"') == 1  # script が動くときは、ページごとの読み直しをしない
    assert "変化があればすぐ画面が変わります。" in html and "60秒ごとに自動で読み直します" not in html
    # 札は、最初の知らせが届くまで見せない（場所だけ取る）。出すのは script
    # 札は押せる（button）。押すと script が今すぐ読み直す
    assert ('<button type="button" id="live" class="live wait" title="今すぐ読み直す"><i></i>'
            '<span id="live-text">自動更新</span></button>') in html
    assert "「自動更新」を押すと、今すぐ読み直します。" in html
    assert ".live.wait{visibility:hidden}" in html
    assert "● 動作中" in html


def test_page_2_corrected_to_first_page_is_live_too(store):
    """完了が20件以下のときの /?page=2 は1ページ目に補正される。そこにも目印と noscript の読み直しがある。"""
    _complete_many(store, 3)
    html = _page(store, "/?page=2")
    assert "data-mark=" in _main_tag(html)
    assert '<noscript><meta http-equiv="refresh" content="60;url=/"></noscript>' in html


def test_real_second_page_has_no_mark_and_no_refresh(store):
    _complete_many(store, 21)
    html = _page(store, "/?page=2")
    tag = _main_tag(html)
    assert "data-mark" not in tag and "data-now=" in tag  # 時計だけ動かす。知らせにはつながない
    assert 'http-equiv="refresh"' not in html and 'id="live"' not in html
    assert "変化があればすぐ画面が変わります" not in html


def test_without_origin_the_page_keeps_the_old_refresh_and_has_no_script(store):
    html = _page(store, origin="")
    assert '<meta http-equiv="refresh" content="60">' in html and "<noscript>" not in html
    assert "<script" not in html and "data-mark" not in html and 'id="live"' not in html
    assert _main_tag(html) == "<main>"


def test_main_contains_no_script_and_the_page_has_exactly_one(store):
    job_id = _processing_job(store)
    store.save_caption(job_id, {"title": "t", "channel_name": "c"}, at(10))
    html = _page(store)
    main = html[html.index("<main"):html.index("</main>")]
    assert "<script" not in main
    assert html.count("<script>") == 1 and html.index("<script>") > html.index("</main>")
    assert "</script>" not in web.STATUS_PAGE_SCRIPT


def test_embedded_script_uses_only_text_content_and_the_two_paths():
    script = web.STATUS_PAGE_SCRIPT
    assert "innerHTML" not in script and "outerHTML" not in script and "insertAdjacentHTML" not in script
    assert "document.write" not in script and "eval(" not in script
    assert set(re.findall(r'"(/[^"]*)"', script)) == {"/", "/api/v1/status/events", "/api/v1/status/page"}
    assert script.count("location.replace") == 1  # 自動更新が動かない端末の、60秒ごとの読み直しの代わりだけ


def _segments(html: str) -> list[tuple[str, str]]:
    """処理中のカードの3本のバーの（状態, 見える文字）。"""
    found = re.findall(r'<div class="seg (\w+)"><span class="track"></span><span class="name">(.*?)</span></div>', html)
    return [(state, re.sub(r"<[^>]+>", "", label)) for state, label in found]


def test_processing_card_caption_stage_shows_pending_title_and_video_id(store):
    _processing_job(store)  # 処理中にした時刻は at(5)
    html = _page(store, now=at(46))
    assert '<span class="pending-title">題名を取得中…</span>' in html
    assert f'<div class="channel">{vid(1)}</div>' in html
    assert _segments(html) == [("now", "字幕中 41秒"), ("todo", "要約"), ("todo", "文書")]
    assert "始めてから 41秒" in re.sub(r"<[^>]+>", "", html)
    since = int(at(5).timestamp() * 1000)
    assert html.count(f'data-since="{since}"') == 2  # いまの段階と「始めてから」


def test_processing_card_summary_stage(store):
    job_id = _processing_job(store)
    store.save_caption(job_id, {"title": "動画の題名", "channel_name": "チャンネル"}, at(29))
    html = _page(store, now=at(70))
    assert "題名を取得中" not in html and "動画の題名" in html and '<div class="channel">チャンネル</div>' in html
    assert _segments(html) == [("done", "✓字幕"), ("now", "要約中 41秒"), ("todo", "文書")]
    assert "始めてから 1分5秒" in re.sub(r"<[^>]+>", "", html)
    assert f'data-since="{int(at(29).timestamp() * 1000)}"' in html


def test_processing_card_document_stage(store):
    job_id = _processing_job(store)
    store.save_caption(job_id, {"title": "動画の題名", "channel_name": "チャンネル"}, at(10))
    store.save_summary(job_id, {"summary_markdown": "x"}, {"cost_usd": 0.02, "seconds": 3}, at(50))
    html = _page(store, now=at(53))
    assert _segments(html) == [("done", "✓字幕"), ("done", "✓要約"), ("now", "文書中 3秒")]


def test_processing_card_failure_document_shows_failed_and_skipped(store):
    """字幕が2回失敗して失敗文書を作っている間：字幕は失敗、要約は省略。読み上げ用の文字を添える。"""
    job_id = _processing_job(store)
    store.record_failure(job_id, Stage.CAPTION, {"error_code": "X", "metadata": {"title": "失敗でも分かった題名"}}, at(10))
    store.claim_next(at(100))
    store.record_failure(job_id, Stage.CAPTION, {"error_code": "X", "metadata": {"title": "失敗でも分かった題名"}}, at(104))
    assert store.get_job(job_id).doc_kind == DocKind.CAPTION_FAILED
    html = _page(store, now=at(110))
    assert _segments(html) == [("failed", "✕字幕（失敗）"), ("skipped", "－要約（省略）"), ("now", "文書中 6秒")]
    assert '<span aria-hidden="true">✕</span>字幕<span class="sr">（失敗）</span>' in html
    assert '<span aria-hidden="true">－</span>要約<span class="sr">（省略）</span>' in html
    assert "失敗でも分かった題名" in html and "題名を取得中" not in html
    assert "始めてから 10秒" in re.sub(r"<[^>]+>", "", html)


def test_no_processing_shows_none_and_no_progress(store):
    html = _page(store)
    main = html[html.index("<main"):html.index("</main>")]
    assert '<p class="empty">なし</p>' in main and 'class="progress"' not in main and "data-since" not in main


@pytest.mark.parametrize("seconds, text", [
    (0, "0秒"), (41, "41秒"), (59, "59秒"), (60, "1分0秒"), (65, "1分5秒"), (3599, "59分59秒"),
    (3600, "1時間0分"), (3725, "1時間2分"), (-5, "0秒"),
])
def test_elapsed_text_forms(seconds, text):
    assert web._elapsed_text(seconds) == text


def test_title_with_script_and_quotes_is_escaped_in_the_processing_card(store):
    job_id = _processing_job(store)
    evil = '<script>window.__pwned=1</script>"><img src=x onerror="window.__pwned=2">'
    store.save_caption(job_id, {"title": evil, "channel_name": '"><b>ch'}, at(10))
    html = _page(store)
    assert "window.__pwned=1</script>" not in html and "<img src=x" not in html and "<b>ch" not in html
    assert "&lt;script&gt;window.__pwned=1&lt;/script&gt;&quot;&gt;&lt;img src=x onerror=&quot;window.__pwned=2&quot;&gt;" in html
    assert html.count("<script>") == 1


def test_cost_chart_radios_carry_japan_dates(store):
    """費用のグラフの選択肢に、日本時間の日付が付く（画面を入れ替えたあと、同じ日を選び直すため）。"""
    late = datetime(2026, 11, 30, 15, 0, 5, tzinfo=timezone.utc)  # 日本時間 12/1 00:00:05
    html = _page(store, now=late)
    assert re.findall(r'id="cd(\d+)" class="sr" data-date="([^"]+)"( checked)?>', html) == [("1", "2026-12-01", " checked")]
    html = _page(store, now=T0)  # 日本時間 11/28
    dates = re.findall(r'id="cd(\d+)" class="sr" data-date="([^"]+)"', html)
    assert len(dates) == 28 and dates[0] == ("1", "2026-11-01") and dates[-1] == ("28", "2026-11-28")


# =====================================================================
# 受付したらすぐ始める・次の1本までの残りを出す（2026-12-02 ユーザー決定。設計書 §5-6）
# =====================================================================

def test_intake_wakes_the_pacer_only_when_something_new_is_accepted(store):
    calls = []
    app = create_app(store, KEY, 155.0, clock=lambda: T0, on_accept=lambda: calls.append(1))
    client = TestClient(app)
    assert client.post("/api/v1/jobs", json={"url": V1}, headers={"x-api-key": KEY}).status_code == 202
    assert calls == [1]
    client.post("/api/v1/jobs", json={"url": V1}, headers={"x-api-key": KEY})  # 同じ動画（まとめ）では起こさない
    assert calls == [1]
    client.post("/api/v1/jobs", json={"url": "https://example.com/"}, headers={"x-api-key": KEY})  # 断りでも起こさない
    assert calls == [1]


def test_runner_wake_ends_the_wait_early_and_stop_does_too(store):
    from docs_worker.job_runner import JobRunner
    runner = JobRunner(store, None, None, None, 155.0)
    started = time.monotonic()
    runner._sleep(0.05)                      # 起こされなければ、言われた秒数だけ待つ
    assert time.monotonic() - started >= 0.04
    runner.wake()
    started = time.monotonic()
    runner._sleep(30)                        # 起こされていれば、すぐ戻る
    assert time.monotonic() - started < 1
    started = time.monotonic()
    runner._sleep(0.05)                      # 1回起きたら、合図は消える
    assert time.monotonic() - started >= 0.04
    runner.stop()
    started = time.monotonic()
    runner._sleep(30)
    assert time.monotonic() - started < 1


def test_run_forever_starts_the_first_job_right_after_wake(store):
    """何も無いときに受け付けた1本目は、次の周回（1分後）を待たずに取り出される。"""
    import threading
    from docs_worker.job_runner import JobRunner
    runner = JobRunner(store, None, None, None, 155.0)
    claimed = threading.Event()
    runner.run_once = lambda now=None: (claimed.set() if store.claim_next(datetime.now(timezone.utc)) else None) or "idle"
    thread = threading.Thread(target=runner.run_forever, daemon=True)
    thread.start()
    time.sleep(0.3)                          # 最初の周回は空振りして、1分の待ちに入っている
    assert not claimed.is_set()
    store.add_videos([(vid(1), f"https://youtu.be/{vid(1)}")], datetime.now(timezone.utc))
    runner.wake()
    assert claimed.wait(3), "起こしても、待ちの1本を取り出しませんでした"
    runner.stop()
    thread.join(3)
    assert not thread.is_alive()


def test_page_shows_time_until_the_next_job_while_waiting_for_the_caption_interval(store):
    add(store, 1)
    store.set_caption_next_allowed_at(at(18))
    html = TestClient(_app(store)).get("/").text
    until = int(at(18).timestamp() * 1000)
    assert f'次の1本まで あと <span class="elapsed" data-until="{until}">18秒</span>' in html
    assert f'<span class="bar" data-until="{until}" style="width:70.0%"></span>' in html
    assert "字幕の取得は1分に1回です" in html and '<p class="empty">なし</p>' not in html


def test_page_says_soon_when_the_interval_has_passed_and_nothing_while_idle_paused_or_processing(store):
    client = TestClient(_app(store))
    store.set_caption_next_allowed_at(at(18))
    assert '<p class="empty">なし</p>' in client.get("/").text and 'class="card next' not in client.get("/").text  # 待ちが無い
    add(store, 1)
    store.set_caption_next_allowed_at(at(-5))
    html = client.get("/").text
    assert '<div class="card next soon" role="status">' in html and "まもなく始まります" in html and 'data-until="' not in html
    store.set_caption_next_allowed_at(at(18))
    store.pause("OpenAI の残高・利用上限切れ", T0)
    assert 'class="card next' not in client.get("/").text                      # 一時停止中は出さない
    store.resume()
    store.claim_next(T0)
    assert 'class="card next' not in client.get("/").text                      # 処理中の1本があれば、そのカードを出す


# --- §5-6 の実装レビュー youtube:8（654b5f0..f2f4b2d）の指摘 ---

def test_review_high_a_job_accepted_during_shutdown_is_not_started_and_runs_once_after_restart(tmp_path):
    """High：止まり始めたあとに受け付けた1本は、起こされても始めない（外部 API は0回）。次の起動で1回だけ処理する。"""
    h = Harness(tmp_path)
    h.runner.request_stop()                  # SIGTERM を受けた（_WorkerServer.handle_exit）
    (job_id,) = h.add("aaaaaaaaaaa")         # 受信の途中だった受付が、そのあとに保存される
    h.runner.wake()
    assert h.run(0) == "idle"
    done = threading.Thread(target=h.runner.run_forever, daemon=True)  # 印が立っていれば、周回を始めずに終わる
    done.start()
    done.join(3)
    assert not done.is_alive()
    assert h.caption.calls == [] and h.summarizer.calls == 0 and h.drive.create_calls == []
    assert h.job(job_id).status == JobStatus.QUEUED
    h.restart(5)
    assert h.run(5) == "completed"
    assert len(h.caption.calls) == 1 and h.summarizer.calls == 1 and len(h.drive.create_calls) == 1


def test_review_high_signal_stops_the_pacer_first_and_intake_does_not_wake_it(store):
    import uvicorn
    order = []
    flag = threading.Event()
    server = worker_main._WorkerServer(uvicorn.Config(lambda *a: None), flag, on_exit=lambda: order.append(flag.is_set()))
    server.handle_exit(signal.SIGTERM, None)
    assert order == [True] and server.should_exit
    # 止まり始めたあとの受付：保存して 202 を返すが、順番係は起こさない
    calls = []
    app = create_app(store, KEY, 155.0, clock=lambda: T0, on_accept=lambda: calls.append(1))
    app.state.shutting_down.set()
    res = TestClient(app).post("/api/v1/jobs", json={"url": V1}, headers={"x-api-key": KEY})
    assert res.status_code == 202 and calls == []
    assert store.status_snapshot(T0).queued_count == 1


def test_review_middle_a_forward_clock_jump_does_not_shorten_the_caption_interval(tmp_path):
    """Middle：壁の時計だけが65秒進んでも、実時間（止まらない時計）で60秒たつまでは字幕 API を呼ばない。"""
    from docs_worker.job_runner import JobRunner
    h = Harness(tmp_path)
    mono = [0.0]
    h.runner = JobRunner(h.store, h.caption, h.summarizer, h.drive, 155.0, clock=lambda: h.clock_now,
                         caption_margin_seconds=0, monotonic=lambda: mono[0])
    h.add("aaaaaaaaaaa")
    assert h.run(0) == "completed" and len(h.caption.calls) == 1
    (second,) = h.add("bbbbbbbbbbb")
    mono[0] = 5.0                            # 実時間は5秒しかたっていない
    assert h.run(65) == "deferred"           # 壁の時計は65秒進んだ（SQLite の予約は過ぎたように見える）
    assert len(h.caption.calls) == 1
    assert h.store.caption_next_allowed_at() == h.job(second).not_before == h.clock_now + timedelta(seconds=55)
    mono[0] = 59.0                           # この1本が始められる時刻（壁の時計で120秒）も、まだ来ていない
    assert h.run(119) == "idle" and len(h.caption.calls) == 1
    mono[0] = 60.0
    assert h.run(121) == "completed" and len(h.caption.calls) == 2


def test_review_middle_page_counts_down_to_the_jobs_own_start_time_not_only_the_caption_interval(store):
    """Middle：一時的な失敗のあとの待ち（その1本の開始できる時刻）が残っている間は、「まもなく」と出さない。"""
    client = TestClient(_app(store))
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(T0)
    store.set_caption_next_allowed_at(at(-10))                 # 字幕 API の予約は過ぎている
    store.defer_without_counting(job_id, at(29 * 60 + 59), T0)  # この1本は、あと 28分59秒… ではなく 29分59秒 始められない
    html = client.get("/").text
    until = int(at(29 * 60 + 59).timestamp() * 1000)
    assert f'次の1本まで あと <span class="elapsed" data-until="{until}">29分59秒</span>' in html
    assert "うまくいかなかったので、時間をあけてもう一度試します" in html and "字幕の取得は1分に1回です" not in html
    assert 'class="card next soon"' not in html
    # 順番係は、その時刻に起きる（次の周回の1分後まで待たせない）
    from docs_worker.job_runner import JobRunner
    now = [at(29 * 60 + 40)]
    runner = JobRunner(store, None, None, None, 155.0, clock=lambda: now[0], monotonic=lambda: 0.0)
    assert runner._seconds_until_next_run(0.0) == pytest.approx(19, abs=0.01)
    # 字幕の予約のほうが遅ければ、予約までの残りと、字幕の理由を出す
    store.set_caption_next_allowed_at(at(30 * 60 + 30))
    html = client.get("/").text
    assert f'data-until="{int(at(30 * 60 + 30).timestamp() * 1000)}">30分30秒</span>' in html and "字幕の取得は1分に1回です" in html


def test_review_middle_a_job_that_already_has_its_caption_does_not_wait_for_the_caption_interval(store):
    client = TestClient(_app(store))
    job_id = add(store, 1).accepted[0]["job_id"]
    store.claim_next(T0)
    store.save_caption(job_id, {"title": "題名"}, T0)
    store.requeue_interrupted(T0)                               # 再起動で待ちへ戻った（字幕は取り終えている）
    store.set_caption_next_allowed_at(at(40))
    html = client.get("/").text
    assert '<div class="card next soon" role="status">' in html and 'data-until="' not in html


# --- 再レビュー youtube:8（f2f4b2d..d566eae）の指摘 ---

def test_rereview_signal_handler_path_takes_no_lock(store):
    """Middle 1：シグナルの受け取りから呼ぶ request_stop は、Event のロックを取らない（wake() の最中に割り込まれても固まらない）。"""
    from docs_worker.job_runner import JobRunner

    class NoTouch:
        def __getattr__(self, name):
            raise AssertionError(f"シグナルの受け取りの中で Event.{name} を使いました")

    runner = JobRunner(store, None, None, None, 155.0)
    real_stop, real_wake = runner._stop, runner._wake
    runner._stop = runner._wake = NoTouch()
    runner.request_stop()                    # ここで Event に触ると AssertionError
    runner._stop, runner._wake = real_stop, real_wake
    assert runner._stopping() and not real_stop.is_set()
    # wake() がロックを持っている最中に割り込まれた形：同じスレッドでロックを持ったまま呼んでも、すぐ戻る
    with real_wake._cond:
        runner.request_stop()
    add(store, 1)
    assert runner.run_once(T0) == "idle" and store.status_snapshot(T0).queued_count == 1
    # 待っている順番係を起こして終わらせるのは、終了処理の stop()
    thread = threading.Thread(target=runner.run_forever, daemon=True)
    thread.start()
    runner.stop()
    thread.join(3)
    assert not thread.is_alive()


def test_rereview_stop_during_the_duplicate_check_does_not_claim_another_job(tmp_path):
    """Middle 2：Drive の重複の探し直しを待っている間に止まり始めたら、戻ったあとも新しい1本を取り出さない。"""
    h = Harness(tmp_path)
    (job_id,) = h.add("aaaaaaaaaaa")
    h.store.claim_next(T0)
    h.store.save_caption(job_id, OK_CAPTION.payload, T0)
    h.store.requeue_interrupted(T0)          # 字幕を取り終えた1本が、待ちにある
    h.runner._run_duplicate_checks = lambda now: h.runner.request_stop()  # 探し直しの応答待ちの間に SIGTERM
    assert h.run(1) == "idle"
    assert h.job(job_id).status == JobStatus.QUEUED and h.summarizer.calls == 0 and h.caption.calls == []


def test_rereview_a_job_that_became_ready_during_another_job_starts_right_after_it(tmp_path):
    """Middle 3：別の1本を処理している間に始められる時刻が来た1本は、その処理が終わったらすぐ（1秒で）次の周回になる。"""
    h = Harness(tmp_path)
    first, second = h.add("aaaaaaaaaaa", "bbbbbbbbbbb")
    h.store.claim_next(T0)
    h.store.save_caption(first, OK_CAPTION.payload, T0)
    h.store.defer_without_counting(first, at(75), T0)        # 一時的な失敗のあと、75秒の時点まで待つ1本（字幕は取り終えている）
    assert h.run(40) == "completed" and h.job(second).status == JobStatus.COMPLETED
    h.clock_now = at(81)                                     # 2本目の処理が終わったのは 81秒の時点
    assert h.runner._seconds_until_next_run(40.0) == 1.0     # 次の周回（100秒の時点）まで待たない
    assert h.run(82) == "completed" and h.job(first).status == JobStatus.COMPLETED
    # 待ちが無くなったら、ふだんの間隔に戻る。一時停止中は、始められる1本があっても早く起きない
    h.clock_now = at(200)                                    # 字幕の予約（100秒の時点）も過ぎたあと
    assert h.runner._seconds_until_next_run(200.0) == pytest.approx(60, abs=0.01)
    h.add("ccccccccccc")
    h.store.pause("OpenAI の残高・利用上限切れ", at(200))
    assert h.runner._seconds_until_next_run(200.0) == pytest.approx(60, abs=0.01)
    h.store.resume()
    assert h.runner._seconds_until_next_run(200.0) == 1.0
