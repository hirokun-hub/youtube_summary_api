"""設計書001 step 5-2: GoogleDocsPublisher（通信はモック）。"""

import json
from unittest.mock import MagicMock

import pytest
import requests

from docs_worker.google_docs_publisher import GoogleDocsPublisher, GoogleError
from docs_worker.models import DocumentDraft, SearchResult

JOB_ID = "12345678-1234-4234-8234-1234567890ab"
VID = "dQw4w9WgXcQ"
DRAFT = DocumentDraft(name="タイトル ｜ ch ｜ 2026-11-20", html="<html><body><h1>x</h1></body></html>",
                      video_id=VID, thumbnail_candidates=[f"https://i.ytimg.com/vi/{VID}/{n}.jpg"
                                                          for n in ("maxresdefault", "sddefault", "hqdefault", "mqdefault")])


def resp(status=200, payload=None, headers=None):
    r = MagicMock(spec=requests.Response)
    r.status_code = status
    r.headers = headers or {}
    if isinstance(payload, Exception):
        r.json.side_effect = payload
    else:
        r.json.return_value = payload if payload is not None else {}
    return r


TOKEN_OK = resp(200, {"access_token": "at-1", "expires_in": 3600})
# 仕上げの最初の読み取り（本文の最後の位置。字体を指定し直す範囲）
END_OK = resp(200, {"body": {"content": [{"paragraph": {"elements": [
    {"startIndex": 1, "endIndex": 10, "textRun": {"textStyle": {"weightedFontFamily": {"fontFamily": "Noto Sans JP"}}}}]}}]}})


class FakeSession:
    """送った要求を記録し、用意した応答（または例外）を順に返す。"""

    def __init__(self, token=None, requests_=None, gets=None):
        self.token_responses = list(token or [TOKEN_OK])
        self.request_responses = list(requests_ or [])
        self.get_responses = list(gets or [])
        self.token_calls = []
        self.request_calls = []
        self.get_calls = []

    @staticmethod
    def _next(queue):
        item = queue.pop(0) if len(queue) > 1 else queue[0]
        if isinstance(item, Exception):
            raise item
        return item

    def post(self, url, **kwargs):
        self.token_calls.append((url, kwargs))
        return self._next(self.token_responses)

    def request(self, method, url, **kwargs):
        self.request_calls.append((method, url, kwargs))
        return self._next(self.request_responses)

    def get(self, url, **kwargs):
        self.get_calls.append(url)
        return self._next(self.get_responses)


def publisher(session):
    return GoogleDocsPublisher("cid", "csecret-SECRET", "rtoken-SECRET", "FOLDER", session=session,
                               token_url="http://tok", drive_base_url="http://drive", upload_base_url="http://up",
                               docs_base_url="http://docs", clock=lambda: 1000.0)


# --- 作成 ---

def test_gp_create_request_shape():
    session = FakeSession(requests_=[resp(200, {"id": "DOC1"})])
    assert publisher(session).create_document(DRAFT, JOB_ID) == "DOC1"
    method, url, kwargs = session.request_calls[0]
    assert method == "POST" and url.startswith("http://up/files?uploadType=multipart")
    assert kwargs["headers"]["Authorization"] == "Bearer at-1"
    body = kwargs["data"].decode("utf-8")
    meta = json.loads(body.split("\r\n\r\n", 1)[1].split("\r\n--", 1)[0])
    assert meta == {"name": DRAFT.name, "mimeType": "application/vnd.google-apps.document",
                    "parents": ["FOLDER"], "appProperties": {"video_id": VID, "job_id": JOB_ID},
                    "properties": {"video_id": VID}}
    assert "Content-Type: text/html; charset=UTF-8" in body and DRAFT.html in body
    token_data = session.token_calls[0][1]["data"]
    assert token_data["grant_type"] == "refresh_token"


def test_gp_access_token_is_reused():
    session = FakeSession(requests_=[resp(200, {"id": "DOC1"})])
    pub = publisher(session)
    pub.create_document(DRAFT, JOB_ID)
    pub.create_document(DRAFT, JOB_ID)
    assert len(session.token_calls) == 1


@pytest.mark.parametrize("status", [400, 403, 404, 429])
def test_gp_create_4xx_is_rejected_not_unknown(status):
    session = FakeSession(requests_=[resp(status, {"error": {"errors": [{"reason": "x"}]}})])
    with pytest.raises(GoogleError) as info:
        publisher(session).create_document(DRAFT, JOB_ID)
    assert info.value.creation_unknown is False


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_gp_create_5xx_is_unknown(status):
    session = FakeSession(requests_=[resp(status)])
    with pytest.raises(GoogleError) as info:
        publisher(session).create_document(DRAFT, JOB_ID)
    assert info.value.creation_unknown is True


@pytest.mark.parametrize("exc", [requests.Timeout("t"), requests.ConnectionError("c")])
def test_gp_create_no_response_is_unknown(exc):
    session = FakeSession(requests_=[exc])
    with pytest.raises(GoogleError) as info:
        publisher(session).create_document(DRAFT, JOB_ID)
    assert info.value.creation_unknown is True


# --- 失敗の見分け ---

@pytest.mark.parametrize("status,reason,kind", [
    (403, "userRateLimitExceeded", GoogleError.TRANSIENT),
    (403, "rateLimitExceeded", GoogleError.TRANSIENT),
    (403, "insufficientFilePermissions", GoogleError.PERMANENT),
    (429, "rateLimitExceeded", GoogleError.TRANSIENT),
    (400, "invalid", GoogleError.PERMANENT),
    (404, "notFound", GoogleError.PERMANENT),
])
def test_gp_drive_error_kinds(status, reason, kind):
    session = FakeSession(requests_=[resp(status, {"error": {"errors": [{"reason": reason}]}}, {"Retry-After": "7"})])
    with pytest.raises(GoogleError) as info:
        publisher(session).create_document(DRAFT, JOB_ID)
    assert info.value.kind == kind
    if kind == GoogleError.TRANSIENT:
        assert info.value.retry_after == 7


def test_gp_401_refreshes_token_once_and_resends():
    session = FakeSession(token=[TOKEN_OK, resp(200, {"access_token": "at-2", "expires_in": 3600})],
                          requests_=[resp(401), resp(200, {"id": "DOC1"})])
    assert publisher(session).create_document(DRAFT, JOB_ID) == "DOC1"
    assert len(session.token_calls) == 2
    assert session.request_calls[1][2]["headers"]["Authorization"] == "Bearer at-2"


def test_gp_401_refresh_invalid_grant_is_auth_expired():
    session = FakeSession(token=[TOKEN_OK, resp(400, {"error": "invalid_grant"})], requests_=[resp(401)])
    with pytest.raises(GoogleError) as info:
        publisher(session).create_document(DRAFT, JOB_ID)
    assert info.value.kind == GoogleError.AUTH_EXPIRED


def test_gp_invalid_grant_on_first_token_is_auth_expired():
    session = FakeSession(token=[resp(400, {"error": "invalid_grant"})])
    with pytest.raises(GoogleError) as info:
        publisher(session).create_document(DRAFT, JOB_ID)
    assert info.value.kind == GoogleError.AUTH_EXPIRED and not info.value.creation_unknown
    assert session.request_calls == []


@pytest.mark.parametrize("status,kind", [(429, GoogleError.TRANSIENT), (500, GoogleError.TRANSIENT),
                                         (400, GoogleError.PERMANENT), (403, GoogleError.PERMANENT)])
def test_gp_docs_error_kinds(status, kind):
    session = FakeSession(requests_=[resp(status, {"error": {"status": "RESOURCE_EXHAUSTED"}})])
    with pytest.raises(GoogleError) as info:
        publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates)
    assert info.value.kind == kind


# --- 仕上げ ---

def test_gp_finish_layout_pageless_and_thumbnail_order_and_width():
    image = resp(200, headers={"Content-Type": "image/jpeg"})
    session = FakeSession(requests_=[END_OK, resp(200), resp(200, {"revisionId": "R1"}), resp(200)], gets=[resp(404), resp(404), image])
    assert publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates) is True
    assert [u.rsplit("/", 1)[1] for u in session.get_calls] == ["maxresdefault.jpg", "sddefault.jpg", "hqdefault.jpg"]
    read = session.request_calls[0]
    assert read[0] == "GET" and read[2]["params"] == {"fields": "body.content"}
    first = session.request_calls[1][2]["json"]["requests"][0]
    assert first["updateDocumentStyle"]["documentStyle"]["documentFormat"]["documentMode"] == "PAGELESS"
    assert session.request_calls[1][1] == "http://docs/documents/DOC1:batchUpdate"
    check = session.request_calls[2]
    assert check[0] == "GET" and check[1] == "http://docs/documents/DOC1"
    assert check[2]["params"] == {"fields": "revisionId,inlineObjects"}
    assert session.request_calls[3][2]["json"]["writeControl"] == {"requiredRevisionId": "R1"}
    second = session.request_calls[3][2]["json"]["requests"][0]["insertInlineImage"]
    assert second["location"] == {"index": 1}
    assert second["uri"].endswith("/hqdefault.jpg")
    assert second["objectSize"]["width"] == {"magnitude": 540, "unit": "PT"}
    # サムネイルの確かめにはアクセストークンを付けない（get は認証なし）


def test_gp_no_thumbnail_continues():
    session = FakeSession(requests_=[END_OK, resp(200), resp(200, {"revisionId": "R1"})], gets=[resp(404)])
    assert publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates) is False
    assert len(session.request_calls) == 3


def test_gp_thumbnail_insert_failure_is_not_error():
    image = resp(200, headers={"Content-Type": "image/jpeg"})
    session = FakeSession(requests_=[END_OK, resp(200), resp(200, {"revisionId": "R1"}), resp(400)], gets=[image])
    assert publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates) is False


# --- 照合 ---

def _page(files, token=None, incomplete=False):
    data = {"files": [{"id": i, "createdTime": t} for i, t in files], "incompleteSearch": incomplete}
    if token:
        data["nextPageToken"] = token
    return resp(200, data)


def test_gp_find_query_and_fields():
    session = FakeSession(requests_=[_page([])])
    assert publisher(session).find_document_by_job_id(JOB_ID).kind == SearchResult.NOT_FOUND
    params = session.request_calls[0][2]["params"]
    assert params["q"] == f"appProperties has {{ key='job_id' and value='{JOB_ID}' }} and trashed = false"
    assert params["fields"] == "nextPageToken,incompleteSearch,files(id,createdTime)"


def test_gp_find_on_second_page_only():
    session = FakeSession(requests_=[_page([], token="p2"), _page([("D2", "2026-11-28T03:00:00Z")])])
    result = publisher(session).find_document_by_job_id(JOB_ID)
    assert result.kind == SearchResult.FOUND and [f.id for f in result.files] == ["D2"]
    assert session.request_calls[1][2]["params"]["pageToken"] == "p2"


@pytest.mark.parametrize("order", ["forward", "reverse"])
def test_gp_find_one_per_page_returns_both(order):
    a, b = ("DA", "2026-11-28T03:00:00Z"), ("DB", "2026-11-28T03:00:09Z")
    pages = [[a], [b]] if order == "forward" else [[b], [a]]
    session = FakeSession(requests_=[_page(pages[0], token="p2"), _page(pages[1])])
    result = publisher(session).find_document_by_job_id(JOB_ID)
    assert result.kind == SearchResult.FOUND
    assert {(f.id, f.created_time) for f in result.files} == {a, b}


def test_gp_find_incomplete_search_is_unknown():
    session = FakeSession(requests_=[_page([], incomplete=True)])
    assert publisher(session).find_document_by_job_id(JOB_ID).kind == SearchResult.UNKNOWN


def test_gp_find_network_failure_mid_pages_is_unknown():
    session = FakeSession(requests_=[_page([], token="p2"), requests.ConnectionError("x")])
    assert publisher(session).find_document_by_job_id(JOB_ID).kind == SearchResult.UNKNOWN


def test_gp_find_http_error_is_unknown():
    session = FakeSession(requests_=[resp(500)])
    assert publisher(session).find_document_by_job_id(JOB_ID).kind == SearchResult.UNKNOWN


def test_gp_find_all_pages_empty_is_not_found():
    session = FakeSession(requests_=[_page([], token="p2"), _page([], token="p3"), _page([])])
    assert publisher(session).find_document_by_job_id(JOB_ID).kind == SearchResult.NOT_FOUND
    assert len(session.request_calls) == 3


def test_gp_find_rejects_bad_job_id():
    with pytest.raises(ValueError):
        publisher(FakeSession()).find_document_by_job_id("x' or name contains '")


def test_gp_repr_hides_secrets():
    assert "SECRET" not in repr(publisher(FakeSession()))


def test_gp_finish_layout_twice_inserts_thumbnail_once():
    """画像の挿入の直後（完了の保存の前）に止まって再開しても、同じ文書に2枚目を入れない。"""
    image = resp(200, headers={"Content-Type": "image/jpeg"})
    session = FakeSession(requests_=[END_OK, resp(200), resp(200, {"revisionId": "R1"}), resp(200),  # 1回目：ページ設定・確認・挿入
                                     resp(200), resp(200, {"revisionId": "R3", "inlineObjects": {"kix.1": {}}})],  # 2回目
                          gets=[image])
    pub = publisher(session)
    assert pub.finish_layout("DOC1", DRAFT.thumbnail_candidates) is True
    assert pub.finish_layout("DOC1", DRAFT.thumbnail_candidates) is True
    inserts = [c for c in session.request_calls
               if c[0] == "POST" and "insertInlineImage" in c[2].get("json", {}).get("requests", [{}])[0]]
    assert len(inserts) == 1


@pytest.mark.parametrize("failure", [resp(503), resp(404), requests.ConnectionError("x")])
def test_gp_inline_image_check_failure_skips_thumbnail_and_completes(failure):
    """再レビュー(A)4：画像の有無の確認だけが失敗したら、画像の追加を見送り、ページ設定は済んだまま完成扱いにする。"""
    image = resp(200, headers={"Content-Type": "image/jpeg"})
    session = FakeSession(requests_=[END_OK, resp(200), failure], gets=[image])
    assert publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates) is False
    assert len(session.request_calls) == 3  # 位置の読み取り・ページ設定・確認だけ。挿入はしない
    assert session.get_calls == []


def test_gp_inline_image_check_auth_expired_is_reported():
    session = FakeSession(token=[TOKEN_OK, resp(400, {"error": "invalid_grant"})], requests_=[END_OK, resp(200), resp(401)])
    with pytest.raises(GoogleError) as info:
        publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates)
    assert info.value.kind == GoogleError.AUTH_EXPIRED


# --- 再レビュー（youtube:2 の5回目）(A)2：Retry-After の2つの形 ---

def test_gp_create_503_http_date_retry_after():
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    when = datetime.now(timezone.utc) + timedelta(hours=4)
    session = FakeSession(requests_=[resp(503, {}, {"Retry-After": format_datetime(when, usegmt=True)})])
    with pytest.raises(GoogleError) as info:
        publisher(session).create_document(DRAFT, JOB_ID)
    assert info.value.creation_unknown is True
    assert 14390 <= info.value.retry_after <= 14400


def test_parse_retry_after_forms():
    from datetime import datetime, timezone
    from docs_worker.models import parse_retry_after
    now = datetime(2026, 11, 29, 0, 0, 0, tzinfo=timezone.utc)
    assert parse_retry_after("120", now) == 120
    assert parse_retry_after("Sun, 29 Nov 2026 04:00:00 GMT", now) == 14400
    assert parse_retry_after("Sat, 28 Nov 2026 23:00:00 GMT", now) == 1  # 過去の日時は「すぐ」
    assert parse_retry_after("あとで", now) is None
    assert parse_retry_after(None, now) is None
    assert parse_retry_after("", now) is None


# --- 再レビュー（youtube:2 の6回目）(A)：照合の Retry-After ---

@pytest.mark.parametrize("header", ["3600", "HTTP-DATE"])
def test_gp_find_429_keeps_retry_after(header):
    from datetime import datetime, timedelta, timezone
    from email.utils import format_datetime
    if header == "HTTP-DATE":
        header = format_datetime(datetime.now(timezone.utc) + timedelta(seconds=3600), usegmt=True)
    session = FakeSession(requests_=[resp(429, {}, {"Retry-After": header})])
    result = publisher(session).find_document_by_job_id(JOB_ID)
    assert result.kind == SearchResult.UNKNOWN and 3590 <= result.retry_after <= 3600


def test_gp_find_network_failure_has_no_retry_after():
    session = FakeSession(requests_=[requests.ConnectionError("x")])
    assert publisher(session).find_document_by_job_id(JOB_ID).retry_after is None


# --- 再レビュー（youtube:2 の11回目）(A)2：画像の挿入を、確かめた版のときだけ反映させる ---

class Hold(BaseException):
    """挿入の応答を待っている間に worker が止まったことの代わり。"""


class FakeDocs:
    """版（revisionId）と画像の枚数を持つ Docs の偽物。requiredRevisionId が今の版と違う更新は断る。
    hold_first_insert=True なら、最初の挿入は受け付けたまま反映を保留し、応答を返さない（Hold）。"""

    def __init__(self, hold_first_insert=False):
        self.revision = 1
        self.images = 0
        self.pending = []
        self.hold_first_insert = hold_first_insert
        self.token_calls = []

    def post(self, url, **kwargs):
        self.token_calls.append(url)
        return TOKEN_OK

    def get(self, url, **kwargs):
        return resp(200, headers={"Content-Type": "image/jpeg"})

    def _apply(self, body):
        required = (body.get("writeControl") or {}).get("requiredRevisionId")
        if required and required != f"R{self.revision}":
            return resp(400, {"error": {"status": "FAILED_PRECONDITION"}})
        for item in body["requests"]:
            if "insertInlineImage" in item:
                self.images += 1
        self.revision += 1
        return resp(200, {})

    def request(self, method, url, **kwargs):
        if method == "GET" and kwargs.get("params", {}).get("fields") == "body.content":
            return END_OK
        if method == "GET":
            data = {"revisionId": f"R{self.revision}"}
            if self.images:
                data["inlineObjects"] = {f"kix.{i}": {} for i in range(self.images)}
            return resp(200, data)
        body = kwargs["json"]
        if self.hold_first_insert and any("insertInlineImage" in r for r in body["requests"]):
            self.hold_first_insert = False
            self.pending.append(body)
            raise Hold()
        return self._apply(body)

    def release_pending(self):
        for body in self.pending:
            self._apply(body)
        self.pending = []


def test_gp_rereview11_a2_held_insert_applied_late_keeps_one_image():
    """最初の挿入を受け付けたまま反映が保留され、その間に止まる。再起動後に挿入し、そのあと保留分が反映されても画像は1枚。"""
    docs = FakeDocs(hold_first_insert=True)
    with pytest.raises(Hold):
        publisher(docs).finish_layout("DOC1", DRAFT.thumbnail_candidates)
    assert docs.images == 0  # 確認の時点ではまだ0枚
    assert publisher(docs).finish_layout("DOC1", DRAFT.thumbnail_candidates) is True  # 再起動後
    assert docs.images == 1
    docs.release_pending()  # 最初の挿入が遅れて反映される
    assert docs.images == 1


def test_gp_rereview11_a2_held_insert_applied_before_restart_check():
    """保留分が再起動後の確認より先に反映された場合は、画像があるので入れ直さない。"""
    docs = FakeDocs(hold_first_insert=True)
    with pytest.raises(Hold):
        publisher(docs).finish_layout("DOC1", DRAFT.thumbnail_candidates)
    docs.release_pending()
    assert docs.images == 1
    assert publisher(docs).finish_layout("DOC1", DRAFT.thumbnail_candidates) is True
    assert docs.images == 1


def test_gp_rereview11_a2_revision_changed_rereads_and_inserts_once():
    """確かめたあとに版が変わって挿入を断られたら、画像の有無を読み直して入れ直す（画像は1枚）。"""
    docs = FakeDocs()
    original = docs.request
    state = {"bumped": False}

    def request(method, url, **kwargs):
        if method == "POST" and "insertInlineImage" in str(kwargs.get("json")) and not state["bumped"]:
            state["bumped"] = True
            docs.revision += 1  # 確かめと挿入の間に、ほかの更新が入った
        return original(method, url, **kwargs)

    docs.request = request
    assert publisher(docs).finish_layout("DOC1", DRAFT.thumbnail_candidates) is True
    assert docs.images == 1


def test_gp_rereview11_a2_no_revision_skips_thumbnail():
    session = FakeSession(requests_=[END_OK, resp(200), resp(200, {})], gets=[resp(200, headers={"Content-Type": "image/jpeg"})])
    assert publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates) is False
    assert len(session.request_calls) == 3  # 版が分からなければ挿入しない


# --- 再レビュー（youtube:2 の12回目）(A)2：版の競合のときだけ読み直して再送する ---

def test_gp_rereview12_a2_insert_429_is_sent_once():
    """画像の挿入が 429・Retry-After 3600。版も変わらない。挿入は1回だけで、サムネイルだけの失敗として完成扱い。"""
    image = resp(200, headers={"Content-Type": "image/jpeg"})
    session = FakeSession(requests_=[END_OK, resp(200), resp(200, {"revisionId": "R1"}),
                                     resp(429, {}, {"Retry-After": "3600"}), resp(200, {"revisionId": "R1"})],
                          gets=[image])
    assert publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates) is False
    inserts = [c for c in session.request_calls if c[0] == "POST" and "writeControl" in c[2].get("json", {})]
    assert len(inserts) == 1


def test_gp_rereview12_a2_insert_4xx_without_revision_change_is_sent_once():
    """4xx で断られても、読み直した版が同じなら版の競合ではないので、同じ挿入を繰り返さない。"""
    image = resp(200, headers={"Content-Type": "image/jpeg"})
    session = FakeSession(requests_=[END_OK, resp(200), resp(200, {"revisionId": "R1"}), resp(400),
                                     resp(200, {"revisionId": "R1"})], gets=[image])
    assert publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates) is False
    inserts = [c for c in session.request_calls if c[0] == "POST" and "writeControl" in c[2].get("json", {})]
    assert len(inserts) == 1


# --- 再レビュー（youtube:2 の13回目）(A)2：再送は「400 かつ版が変わった」ときだけ ---

def test_gp_rereview13_a2_insert_403_with_changing_revision_is_sent_once():
    """挿入は毎回 403、読み直すたびに版が R1 → R2 → R3 と変わる。403 は版の競合ではないので挿入は1回。"""
    image = resp(200, headers={"Content-Type": "image/jpeg"})
    session = FakeSession(requests_=[END_OK, resp(200), resp(200, {"revisionId": "R1"}), resp(403),
                                     resp(200, {"revisionId": "R2"}), resp(403),
                                     resp(200, {"revisionId": "R3"}), resp(403)], gets=[image])
    assert publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates) is False
    inserts = [c for c in session.request_calls if c[0] == "POST" and "writeControl" in c[2].get("json", {})]
    assert len(inserts) == 1


def test_gp_rereview13_a2_insert_400_with_changed_revision_is_resent():
    """400 で断られ、読み直した版が変わっていたときだけ（版の競合）挿入し直す。"""
    image = resp(200, headers={"Content-Type": "image/jpeg"})
    session = FakeSession(requests_=[END_OK, resp(200), resp(200, {"revisionId": "R1"}), resp(400),
                                     resp(200, {"revisionId": "R2"}), resp(200)], gets=[image])
    assert publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates) is True
    inserts = [c for c in session.request_calls if c[0] == "POST" and "writeControl" in c[2].get("json", {})]
    assert [c[2]["json"]["writeControl"]["requiredRevisionId"] for c in inserts] == ["R1", "R2"]


# --- 2026-11-29 実測：Drive の変換がときどき字体を落とす ---

def test_gp_finish_layout_restores_dropped_font_keeping_bold():
    """変換で Arial になった並びだけを Noto Sans JP に戻す。太字は 700 のまま（太さを書かないと太字が消える）。表の中も直す。"""
    arial = {"weightedFontFamily": {"fontFamily": "Arial", "weight": 400}}
    body = {"body": {"content": [
        {"paragraph": {"elements": [
            {"startIndex": 1, "endIndex": 5, "textRun": {"textStyle": dict(arial, bold=True)}},
            {"startIndex": 5, "endIndex": 9, "textRun": {"textStyle": {"weightedFontFamily": {"fontFamily": "Noto Sans JP"}}}},
            {"startIndex": 9, "endIndex": 12, "inlineObjectElement": {}},
        ]}},
        {"table": {"tableRows": [{"tableCells": [{"content": [{"paragraph": {"elements": [
            {"startIndex": 20, "endIndex": 25, "textRun": {"textStyle": arial}}]}}]}]}]}},
    ]}}
    session = FakeSession(requests_=[resp(200, body), resp(200), resp(200, {"revisionId": "R1"})], gets=[resp(404)])
    publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates)
    sent = session.request_calls[1][2]["json"]["requests"]
    assert "updateDocumentStyle" in sent[0]
    fixes = [r["updateTextStyle"] for r in sent[1:]]
    assert [(f["range"]["startIndex"], f["range"]["endIndex"]) for f in fixes] == [(1, 5), (20, 25)]
    assert fixes[0]["textStyle"] == {"weightedFontFamily": {"fontFamily": "Noto Sans JP", "weight": 700}}
    assert fixes[1]["textStyle"] == {"weightedFontFamily": {"fontFamily": "Noto Sans JP", "weight": 400}}
    assert all(f["fields"] == "weightedFontFamily" for f in fixes)


def test_gp_finish_layout_no_font_fix_when_font_is_kept():
    session = FakeSession(requests_=[END_OK, resp(200), resp(200, {"revisionId": "R1"})], gets=[resp(404)])
    publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates)
    assert len(session.request_calls[1][2]["json"]["requests"]) == 1  # ページ設定だけ


@pytest.mark.parametrize("failure,kind", [(resp(503), GoogleError.TRANSIENT), (resp(403), GoogleError.PERMANENT)])
def test_gp_finish_layout_end_index_read_failure_is_layout_failure(failure, kind):
    """位置を読めなければ、ページ設定の失敗と同じに知らせる（仕上げの失敗として数える）。"""
    session = FakeSession(requests_=[failure])
    with pytest.raises(GoogleError) as info:
        publisher(session).finish_layout("DOC1", DRAFT.thumbnail_candidates)
    assert info.value.kind == kind


# --- 設計書001-1 step 1-1：公開の札（properties） ---

DOC = "1AbCdEfGhIjKlMnOpQrStUvWxYz0123456789_-abcd"


def test_gp_001_1_create_has_public_video_id_only():
    """作るときのメタデータに、見えない札（video_id・job_id）と公開の札（video_id だけ）の両方が入る。"""
    session = FakeSession(requests_=[resp(200, {"id": "DOC1"})])
    publisher(session).create_document(DRAFT, JOB_ID)
    body = session.request_calls[0][2]["data"].decode("utf-8")
    meta = json.loads(body.split("\r\n\r\n", 1)[1].split("\r\n--", 1)[0])
    assert meta["appProperties"] == {"video_id": VID, "job_id": JOB_ID}
    assert meta["properties"] == {"video_id": VID}  # job_id は公開の札に入れない


def test_gp_001_1_read_tags_request_shape_and_values():
    payload = {"appProperties": {"video_id": VID, "job_id": JOB_ID, "x": "1"}, "properties": {"video_id": VID}}
    session = FakeSession(requests_=[resp(200, payload)])
    tags = publisher(session).read_tags(DOC)
    method, url, kwargs = session.request_calls[0]
    assert method == "GET" and url == f"http://drive/files/{DOC}"
    assert kwargs["params"]["fields"] == "appProperties,properties"
    assert kwargs["params"]["supportsAllDrives"] == "true"
    assert tags.private == {"video_id": VID, "job_id": JOB_ID, "x": "1"}
    assert tags.public == {"video_id": VID}


def test_gp_001_1_read_tags_without_tags_is_empty_dicts():
    session = FakeSession(requests_=[resp(200, {})])
    tags = publisher(session).read_tags(DOC)
    assert tags.private == {} and tags.public == {}


@pytest.mark.parametrize("status,reason,kind", [
    (404, "notFound", GoogleError.PERMANENT),
    (403, "insufficientFilePermissions", GoogleError.PERMANENT),
    (403, "userRateLimitExceeded", GoogleError.TRANSIENT),
    (429, "rateLimitExceeded", GoogleError.TRANSIENT),
    (503, None, GoogleError.TRANSIENT),
])
def test_gp_001_1_read_tags_error_kinds(status, reason, kind):
    payload = {"error": {"errors": [{"reason": reason}]}} if reason else {}
    session = FakeSession(requests_=[resp(status, payload)])
    with pytest.raises(GoogleError) as info:
        publisher(session).read_tags(DOC)
    assert info.value.kind == kind


def test_gp_001_1_read_tags_network_failure_is_transient():
    session = FakeSession(requests_=[requests.ConnectionError("x")])
    with pytest.raises(GoogleError) as info:
        publisher(session).read_tags(DOC)
    assert info.value.kind == GoogleError.TRANSIENT


def test_gp_001_1_read_tags_invalid_json_is_transient():
    session = FakeSession(requests_=[resp(200, ValueError("bad"))])
    with pytest.raises(GoogleError) as info:
        publisher(session).read_tags(DOC)
    assert info.value.kind == GoogleError.TRANSIENT


def test_gp_001_1_add_public_video_id_sends_properties_only():
    session = FakeSession(requests_=[resp(200, {"id": DOC})])
    publisher(session).add_public_video_id(DOC, VID)
    method, url, kwargs = session.request_calls[0]
    assert method == "PATCH" and url == f"http://drive/files/{DOC}"
    assert kwargs["json"] == {"properties": {"video_id": VID}}  # 名前・中身・appProperties は送らない
    assert "data" not in kwargs
    assert kwargs["params"]["supportsAllDrives"] == "true"


@pytest.mark.parametrize("status,reason,kind", [
    (403, "userRateLimitExceeded", GoogleError.TRANSIENT),
    (403, "insufficientFilePermissions", GoogleError.PERMANENT),
    (429, "rateLimitExceeded", GoogleError.TRANSIENT),
    (400, "invalid", GoogleError.PERMANENT),
    (404, "notFound", GoogleError.PERMANENT),
    (500, None, GoogleError.TRANSIENT),
])
def test_gp_001_1_add_public_video_id_error_kinds_same_as_drive(status, reason, kind):
    payload = {"error": {"errors": [{"reason": reason}]}} if reason else {}
    session = FakeSession(requests_=[resp(status, payload)])
    with pytest.raises(GoogleError) as info:
        publisher(session).add_public_video_id(DOC, VID)
    assert info.value.kind == kind


def test_gp_001_1_add_public_video_id_network_failure_is_transient():
    session = FakeSession(requests_=[requests.Timeout("t")])
    with pytest.raises(GoogleError) as info:
        publisher(session).add_public_video_id(DOC, VID)
    assert info.value.kind == GoogleError.TRANSIENT


def test_gp_001_1_tag_operations_auth_expired():
    session = FakeSession(token=[resp(400, {"error": "invalid_grant"})], requests_=[resp(200, {})])
    with pytest.raises(GoogleError) as info:
        publisher(session).read_tags(DOC)
    assert info.value.kind == GoogleError.AUTH_EXPIRED
    with pytest.raises(GoogleError) as info:
        publisher(session).add_public_video_id(DOC, VID)
    assert info.value.kind == GoogleError.AUTH_EXPIRED
    assert session.request_calls == []


@pytest.mark.parametrize("bad", ["abc'def", "short", "x" * 12, ""])
def test_gp_001_1_add_public_video_id_rejects_bad_video_id(bad):
    session = FakeSession(requests_=[resp(200, {})])
    with pytest.raises(ValueError):
        publisher(session).add_public_video_id(DOC, bad)
    assert session.request_calls == []


@pytest.mark.parametrize("bad", ["../files", "a/b", "a?b", ""])
def test_gp_001_1_tag_operations_reject_bad_document_id(bad):
    session = FakeSession(requests_=[resp(200, {})])
    with pytest.raises(ValueError):
        publisher(session).read_tags(bad)
    with pytest.raises(ValueError):
        publisher(session).add_public_video_id(bad, VID)
    assert session.request_calls == []
