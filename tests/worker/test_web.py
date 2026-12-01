"""設計書001 step 3-4・7-1: 受付 API・状態 API・状態ページ（FastAPI の TestClient）。"""

import json
from datetime import datetime, timedelta, timezone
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

def _complete(store, url_id, title, doc_id, now=NOW, layout_failed=False, channel=None):
    job_id = store.add_videos([(url_id, f"https://youtu.be/{url_id}")], now).accepted[0]["job_id"]
    store.claim_next(now)
    store.save_caption(job_id, {"title": title, "channel_name": channel} if channel else {"title": title}, now)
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
        "default-src 'none'; style-src 'unsafe-inline'; img-src https://i.ytimg.com; base-uri 'none'; "
        "form-action 'none'; frame-ancestors 'none'")
    assert res.headers["x-content-type-options"] == "nosniff"
    assert res.headers["referrer-policy"] == "no-referrer"
    assert '<meta http-equiv="refresh" content="60">' in res.text
    assert "<script" not in res.text  # JavaScript は使わない（グラフもサーバーで SVG に描く）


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
    assert "● 動作中" in text and "待ち" in text and "やり直し待ち" in text
    assert "今月の費用（11月）" in text and "先月（10月）" in text
    assert "今日 <b>7.1円</b>" in text  # 0.046 ドル × 155 = 7.13円（2本分）
    assert '<div class="hero">7.1円</div>' in text  # 今月も小数第1位まで


def test_web_status_page_shows_pause_reason(client, store):
    job_id = store.add_videos([("aaaaaaaaaaa", "u")], NOW).accepted[0]["job_id"]
    store.claim_next(NOW)
    store.pause("OpenAI の残高・利用上限切れ", NOW, job_id=job_id)
    text = client.get("/").text
    assert "● 一時停止中" in text and "OpenAI の残高・利用上限切れ" in text and "● 動作中" not in text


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


# --- 状態ページの見た目（2026-11-29 ユーザーの依頼：サムネイル・チャンネル名・日付の区切り・ページ分け・今月と先月の費用） ---

def test_web_status_page_thumbnail_is_built_from_video_id(client, store):
    _complete(store, "aaaaaaaaaaa", "動画", "DOC_A")
    text = client.get("/").text
    assert '<img class="thumb" src="https://i.ytimg.com/vi/aaaaaaaaaaa/mqdefault.jpg"' in text


def test_web_status_page_shows_channel_and_day_heading(client, store):
    _complete(store, "aaaaaaaaaaa", "動画", "DOC_A", channel="<b>テストch</b>")
    text = client.get("/").text
    assert '<div class="channel">&lt;b&gt;テストch&lt;/b&gt;</div>' in text
    assert '<li class="day" data-key="day-11/28（土）">11/28（土）</li>' in text  # NOW は日本時間 11/28 12:00


def test_web_status_page_pagination(client, store, monkeypatch):
    import docs_worker.job_store as js
    monkeypatch.setattr(js, "STATUS_PAGE_SIZE", 2)
    for n in range(5):
        _complete(store, f"{n:011d}", f"動画{n}", f"DOC_{n}", now=NOW + timedelta(minutes=n))
    first = client.get("/").text
    assert "1 / 3 ページ" in first and 'href="?page=2"' in first and "動画4" in first and "動画2" not in first
    assert '<meta http-equiv="refresh" content="60">' in first
    second = client.get("/?page=2").text
    assert "2 / 3 ページ" in second and "動画2" in second and "動画4" not in second
    assert '<meta http-equiv="refresh"' not in second  # 古いページは自動で読み直さない


@pytest.mark.parametrize("value,shown", [
    ("3", 3), ("+2", 2), ("999", 3), ("1000000", 3), ("9" * 5000, 3),  # 整数にできる大きな値は最後のページ
    ("0", 1), ("-1", 1), ("-99999999", 1),  # 整数にできる小さな値は最初のページ
    ("abc", 1), ("", 1), ("1.5", 1), ("²", 1), ("１", 1), ("٣", 1), ("1e3", 1),  # 整数にできない値は1ページ目
])
def test_web_status_page_number_out_of_range(client, store, monkeypatch, value, shown):
    """レビュー（Middle 5）：範囲の外・無効なページ番号でも HTTP 200 で、端のページか1ページ目を返す。"""
    import docs_worker.job_store as js
    monkeypatch.setattr(js, "STATUS_PAGE_SIZE", 2)
    for n in range(5):
        _complete(store, f"{n:011d}", f"動画{n}", f"DOC_{n}", now=NOW + timedelta(minutes=n))
    res = client.get("/", params={"page": value})
    assert res.status_code == 200
    assert f"{shown} / 3 ページ" in res.text


def test_web_status_page_daily_chart(client, store):
    """レビュー（Middle 1）：日ごとの額は JavaScript なしで、棒（label）を選ぶとページの中に出る。初めは今日。"""
    _complete(store, "aaaaaaaaaaa", "動画", "DOC_A")
    text = client.get("/").text
    assert "<script" not in text
    assert 'aria-label="11月の日ごとの費用' in text
    # NOW は日本時間 11/28。選べるのは 1〜28日、29・30日は空の列
    assert text.count('name="cost-day"') == 28 and text.count("<label for=\"cd") == 28
    assert '<input type="radio" name="cost-day" id="cd28" class="sr" data-date="2026-11-28" checked>' in text
    assert '<span class="r r28">11/28（土） 3.6円</span>' in text  # 費用のある日
    assert '<span class="r r1">11/1（日） 0.0円</span>' in text  # 0円の日も選べる
    assert text.count('<span class="fill zero"></span>') == 27
    assert "#cd28:checked~.readout .r28{display:inline}" in text
    assert "#cd1:focus-visible~.bars .b1{outline" in text  # キーボードで選んでいる棒が分かる


def test_web_status_page_tiny_cost_is_not_zero(client, store):
    """レビュー（Middle 4）：丸めると 0.0円 になる正の額は「0.1円未満」と出す。今月の大きな表示も同じ。"""
    job_id = store.add_videos([("aaaaaaaaaaa", "u")], NOW).accepted[0]["job_id"]
    store.claim_next(NOW)
    store.record_summary_attempt_cost(job_id, {"cost_usd": 0.0002}, NOW)  # 0.031円
    text = client.get("/").text
    assert '<div class="hero">0.1円未満</div>' in text
    assert "今日 <b>0.1円未満</b>" in text and "11/28（土） 0.1円未満" in text
    assert "先月（10月）<b>0.0円</b>" in text  # 使っていない月は 0.0円 のまま


def test_web_status_page_failed_row_shows_seconds_and_cost(client, store):
    """レビュー（Middle 2）：失敗で確定の行にも時間と費用を出す。費用は記録済みの試行の合計、測っていない時間は —。"""
    later = NOW + timedelta(minutes=5)
    # 要約が2回失敗（どちらも使用量が返り費用がかかった）→【要約失敗】ドキュメントあり
    a = store.add_videos([("aaaaaaaaaaa", "u")], NOW).accepted[0]["job_id"]
    store.claim_next(NOW)
    store.save_caption(a, {"title": "要約失敗の動画"}, NOW)
    for when in (NOW, later):
        store.record_summary_attempt_cost(a, {"cost_usd": 0.02}, when)
        store.record_failure(a, Stage.SUMMARY, {"error_code": "BAD_OUTPUT"}, when)
        store.claim_next(later)
    store.mark_document_creation_started(a, DocKind.SUMMARY_FAILED, later)
    store.save_document_id(a, "FAILDOC", later)
    store.complete(a, None, later)
    # 要約は成功（4秒）したが、文書を作れずに確定（ドキュメントなし）
    b = store.add_videos([("bbbbbbbbbbb", "u")], NOW).accepted[0]["job_id"]
    store.claim_next(later)
    store.save_caption(b, {"title": "作成失敗の動画"}, later)
    store.save_summary(b, {}, {"cost_usd": 0.01, "seconds": 4.2}, later)
    for _ in range(2):
        store.record_failure(b, Stage.CREATE, {"error_code": "G403"}, later)
        store.claim_next(later + timedelta(hours=1))
    text = client.get("/").text
    failed = text.split("失敗で確定", 1)[1]
    assert "https://docs.google.com/document/d/FAILDOC/edit" in failed
    assert "—・6.2円・理由：" in failed  # 0.04 ドル × 155 = 6.2円。要約の時間は測れていない
    assert "4秒・1.6円・理由：Google ドキュメントを作れませんでした" in failed
