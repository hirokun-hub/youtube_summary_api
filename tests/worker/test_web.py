"""設計書001 step 3-4・7-1: 受付 API・状態 API・状態ページ（FastAPI の TestClient）。"""

import json
from datetime import datetime, timezone
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

from docs_worker.job_store import DocKind, JobStore, Stage
from docs_worker.web import MAX_BODY_BYTES, create_app

KEY = "k" * 40
NOW = datetime(2026, 11, 28, 3, 0, 0, tzinfo=timezone.utc)
V1 = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
V2 = "https://youtu.be/aaaaaaaaaaa"
V3 = "https://m.youtube.com/watch?v=bbbbbbbbbbb"


@pytest.fixture
def store(tmp_path):
    return JobStore(tmp_path / "w.db")


@pytest.fixture
def client(store):
    return TestClient(create_app(store, KEY, 155.0, clock=lambda: NOW))


def post(client, body, key=KEY, **kwargs):
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["X-API-KEY"] = key
    data = body if isinstance(body, (bytes, str)) or kwargs.get("raw") else json.dumps(body)
    return client.post("/api/v1/jobs", content=data, headers=headers)


# --- 鍵 ---

@pytest.mark.parametrize("key", [None, "", "wrong", KEY + "x"])
def test_web_rejects_missing_or_wrong_key(client, store, key):
    res = post(client, {"url": V1}, key=key)
    assert res.status_code == 401
    assert store.status_snapshot(NOW).queued_count == 0  # ストックが増えない


def test_web_checks_key_before_reading_body(client):
    """鍵の無い・違う要求では、本文を読む前に 401 を返す。"""
    with patch("docs_worker.web._read_limited_body") as reader:
        res = post(client, {"url": V1}, key="wrong")
    assert res.status_code == 401
    reader.assert_not_called()


# --- url と urls ---

def test_web_single_url_returns_202_and_message(client):
    res = post(client, {"url": V1})
    assert res.status_code == 202
    body = res.json()
    assert body["message"] == "受け付けました（待ち 1本）"
    assert body["accepted_count"] == 1 and len(body["jobs"][0]["job_id"]) == 36
    res2 = post(client, {"url": V2})
    assert res2.json()["message"] == "受け付けました（待ち 2本）"


def test_web_single_duplicate_message(client):
    post(client, {"url": V1})
    res = post(client, {"url": "https://youtu.be/dQw4w9WgXcQ"})
    assert res.status_code == 202
    assert res.json()["message"] == "すでに受付済みです（待ち 1本）"
    assert res.json()["merged_count"] == 1


def test_web_batch_merges_and_rejects(client):
    res = post(client, {"urls": [V1, V2, V1, "https://example.com/x"]})
    assert res.status_code == 202
    body = res.json()
    assert body["accepted_count"] == 2 and body["merged_count"] == 1
    assert body["rejected"] == [{"url": "https://example.com/x", "reason": "YouTube の動画 URL ではありません"}]
    assert body["message"] == "受付 2本・重複で省略 1本・受け付けられないURL 1本（待ち 2本）"
    ids = ",".join(j["job_id"] for j in body["jobs"])
    status = client.get(f"/api/v1/jobs?ids={ids}").json()
    assert {j["job_id"] for j in status["jobs"]} == {j["job_id"] for j in body["jobs"]}
    assert all(j["status"] == "queued" for j in status["jobs"])


def test_web_mobile_url_is_accepted(client, store):
    res = post(client, {"url": V3})
    assert res.status_code == 202
    assert res.json()["jobs"][0]["video_id"] == "bbbbbbbbbbb"


# --- 422・413 ---

@pytest.mark.parametrize("body", [
    {},
    {"url": V1, "urls": [V1]},
    {"urls": []},
    {"url": 123},
    {"urls": [V1, 5]},
    {"url": V1, "extra": 1},
    [V1],
    "not json",
])
def test_web_bad_shape_is_422(client, body):
    res = post(client, body if body != "not json" else b"not json")
    assert res.status_code == 422


def test_web_no_youtube_url_is_422(client, store):
    res = post(client, {"urls": ["https://example.com/a", "ftp://youtu.be/aaaaaaaaaaa"]})
    assert res.status_code == 422
    assert len(res.json()["rejected"]) == 2
    assert store.status_snapshot(NOW).queued_count == 0


def test_web_too_large_body_is_413(client):
    big = json.dumps({"urls": [V1] * (MAX_BODY_BYTES // 40 + 10)})
    assert len(big) > MAX_BODY_BYTES
    assert post(client, big).status_code == 413


def test_web_chunked_body_without_content_length_is_413(client):
    """Content-Length が無い（chunked）1MB 超えの本文も、実際に受け取った量で 413 にする。"""
    def chunks():
        yield b'{"urls": ['
        for _ in range(MAX_BODY_BYTES // 1000 + 5):
            yield (b'"' + b"a" * 996 + b'",')
        yield b'"x"]}'

    res = client.post("/api/v1/jobs", content=chunks(),
                      headers={"X-API-KEY": KEY, "Content-Type": "application/json"})
    assert res.status_code == 413


# --- 状態 API ---

def test_web_get_jobs_reports_failures_and_document_url(client, store):
    job_id = post(client, {"url": V1}).json()["jobs"][0]["job_id"]
    store.claim_next(NOW)
    store.record_failure(job_id, Stage.CAPTION, {"error_code": "TRANSCRIPT_DISABLED"}, NOW)
    body = client.get(f"/api/v1/jobs?ids={job_id},nope").json()
    job = body["jobs"][0]
    assert job["status"] == "retry_wait" and job["failures"]["caption"] == 1
    assert job["last_error"] == "TRANSCRIPT_DISABLED" and job["document_url"] is None
    assert body["not_found"] == ["nope"]


def test_web_get_jobs_needs_no_key(client):
    assert client.get("/api/v1/jobs?ids=").status_code == 200


def test_web_healthz(client):
    assert client.get("/healthz").json() == {"status": "ok"}


def test_web_docs_are_disabled(client):
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404


# --- 状態ページ（step 7-1） ---

def _complete(store, url_id, title, doc_id, now=NOW, layout_failed=False):
    job_id = store.add_videos([(url_id, f"https://youtu.be/{url_id}")], now).accepted[0]["job_id"]
    store.claim_next(now)
    store.save_caption(job_id, {"title": title}, now)
    store.save_summary(job_id, {}, {"cost_usd": 0.023, "seconds": 41.2}, now)
    store.save_document_id(job_id, doc_id, now)
    if layout_failed:
        for _ in range(2):
            store.record_failure(job_id, Stage.FINISH, {"error_code": "D400"}, now)
    else:
        store.complete(job_id, {"summary_seconds": 41.2, "cost_usd": 0.023}, now)
    return job_id


def test_web_status_page_headers(client):
    res = client.get("/")
    assert res.status_code == 200
    assert res.headers["content-security-policy"] == (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["referrer-policy"] == "no-referrer"
    assert '<meta http-equiv="refresh" content="60">' in res.text
    assert "<img" not in res.text  # サムネイルは出さない


def test_web_status_page_contents_and_escape(client, store):
    _complete(store, "aaaaaaaaaaa", "<script>alert(1)</script>動画", "DOC_A")
    _complete(store, "ccccccccccc", "書式失敗の動画", "DOC_C", layout_failed=True)
    failed_id = store.add_videos([("bbbbbbbbbbb", "https://youtu.be/bbbbbbbbbbb")], NOW).accepted[0]["job_id"]
    store.claim_next(NOW)
    store.record_failure(failed_id, Stage.CREATE, {"error_code": "G403"}, NOW)
    store.claim_next(datetime(2026, 11, 28, 3, 5, tzinfo=timezone.utc))
    store.record_failure(failed_id, Stage.CREATE, {"error_code": "G403"}, NOW)
    store.add_videos([("ddddddddddd", "https://youtu.be/ddddddddddd")], NOW)

    text = client.get("/").text
    assert "<script>alert(1)</script>" not in text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;動画" in text
    assert 'href="https://docs.google.com/document/d/DOC_A/edit"' in text
    assert "書式の設定に失敗" in text
    assert "Google ドキュメントを作れませんでした" in text
    assert "動作中" in text and "待ち" in text and "やり直し待ち" in text
    assert "費用（今日）" in text and "費用（全期間）" in text
    assert "7.1円" in text  # 0.046 ドル × 155 = 7.13円（2本分）


def test_web_status_page_shows_pause_reason(client, store):
    job_id = store.add_videos([("aaaaaaaaaaa", "u")], NOW).accepted[0]["job_id"]
    store.claim_next(NOW)
    store.pause("OpenAI の残高・利用上限切れ", NOW, job_id=job_id)
    text = client.get("/").text
    assert "一時停止中：OpenAI の残高・利用上限切れ" in text


def test_web_status_page_failure_document_link(client, store):
    job_id = store.add_videos([("aaaaaaaaaaa", "u")], NOW).accepted[0]["job_id"]
    store.claim_next(NOW)
    store.record_failure(job_id, Stage.CAPTION, {"error_code": "TRANSCRIPT_DISABLED"}, NOW)
    store.claim_next(datetime(2026, 11, 28, 3, 5, tzinfo=timezone.utc))
    store.record_failure(job_id, Stage.CAPTION, {"error_code": "TRANSCRIPT_DISABLED"}, NOW)
    store.mark_document_creation_started(job_id, DocKind.CAPTION_FAILED, NOW)
    store.save_document_id(job_id, "FAILDOC", NOW)
    store.complete(job_id, None, NOW)
    text = client.get("/").text
    assert "字幕が無効になっています" in text
    assert "https://docs.google.com/document/d/FAILDOC/edit" in text


# --- レビュー（youtube:2）の指摘への回帰テスト ---

def test_web_review_a7_status_api_returns_all_201(client):
    """(A)7：受付が返した201件の ID を問い合わせると、201件すべてが返る（黙って落とさない）。"""
    urls = [f"https://youtu.be/{i:011d}" for i in range(201)]
    ids = [j["job_id"] for j in post(client, {"urls": urls}).json()["jobs"]]
    assert len(ids) == 201
    body = client.get("/api/v1/jobs?ids=" + ",".join(ids)).json()
    assert len(body["jobs"]) == 201 and body["not_found"] == []
    body = client.get("/api/v1/jobs?ids=" + ",".join(ids + ["missing"])).json()
    assert len(body["jobs"]) == 201 and body["not_found"] == ["missing"]


def test_web_review_a6_intake_db_work_runs_off_event_loop(client, store):
    """(A)6：受付の URL 判定と SQLite への書き込みは別スレッドで行う（イベントループを止めない）。"""
    import asyncio
    seen = {}
    original = store.add_videos

    def spy(*args, **kwargs):
        try:
            asyncio.get_running_loop()
            seen["on_loop"] = True
        except RuntimeError:
            seen["on_loop"] = False  # 動いているイベントループが無い＝別スレッド
        return original(*args, **kwargs)

    store.add_videos = spy
    assert post(client, {"url": V1}).status_code == 202
    assert seen["on_loop"] is False
