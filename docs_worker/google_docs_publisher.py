"""GoogleDocsPublisher：DocumentDraft を Google ドキュメントにする（設計書001 §5-2・§5-3・§6-2）。

手順：リフレッシュトークンでアクセストークンを得る（期限まで使い回す）→ Drive multipart アップロードで HTML を
Google ドキュメントに変換（appProperties に video_id と job_id、properties に video_id）→ Docs batchUpdate で PAGELESS → サムネイルを index 1 に挿入。
失敗は「Google 許可切れ」「一時的な失敗」「待っても直らない失敗」の3つに分けて GoogleError で知らせる。
作成要求では、さらに「結果不明」（応答なし・5xx）を creation_unknown で知らせる。
公開の札（properties の video_id）は、どのアプリ（ユーザーの gws）からも読める。AI が動画 ID で文書を探すため（設計書001-1）。
"""

import json
import logging
import re
import time
import uuid

import requests

from docs_worker.models import DocumentDraft, DocumentTags, FoundFile, SearchResult, parse_retry_after

logger = logging.getLogger(__name__)

GOOGLE_DOC_MIME = "application/vnd.google-apps.document"
DOCUMENT_FONT = "Noto Sans JP"  # 文書の字体（設計書 §5-4）
THUMBNAIL_WIDTH_PT = 540
TOKEN_TIMEOUT = (10, 30)
CREATE_TIMEOUT = (10, 120)
API_TIMEOUT = (10, 60)
THUMBNAIL_CHECK_TIMEOUT = (5, 15)
THUMBNAIL_INSERT_ATTEMPTS = 3  # 版が変わって断られたら、画像の有無を読み直して挿入し直す回数
TOKEN_REFRESH_MARGIN_SECONDS = 60
SEARCH_PAGE_SIZE = 100
DRIVE_TRANSIENT_403_REASONS = frozenset({"userRateLimitExceeded", "rateLimitExceeded"})
_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
_DOCUMENT_ID_RE = re.compile(r"[A-Za-z0-9_-]+")  # URL の道に入れるので、ほかの文字は断る
_JOB_ID_RE = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


class GoogleError(Exception):
    AUTH_EXPIRED = "auth_expired"  # 許可切れ（一時停止）
    TRANSIENT = "transient"        # 一時的な失敗（回数に数えず後回し）
    PERMANENT = "permanent"        # 待っても直らない失敗

    def __init__(self, kind: str, status: int | None = None, reason: str | None = None,
                 retry_after: int | None = None, creation_unknown: bool = False):
        super().__init__(f"Google の失敗: 種類={kind} status={status} reason={reason}")
        self.kind = kind
        self.status = status
        self.reason = reason
        self.retry_after = retry_after
        self.creation_unknown = creation_unknown  # 作成要求の成否を確定できない（作り直さず照合する）

    @property
    def error_code(self) -> str:
        return f"GOOGLE_{self.status or 'NETWORK'}" + (f"_{self.reason}" if self.reason else "")


def _retry_after(response: requests.Response) -> int | None:
    """秒数と HTTP 日時のどちらの形でも読む（RFC 9110 §10.2.3）。"""
    return parse_retry_after(response.headers.get("Retry-After"))


def _drive_reasons(response: requests.Response) -> list[str]:
    try:
        error = (response.json() or {}).get("error") or {}
    except ValueError:
        return []
    if not isinstance(error, dict):
        return []
    return [e.get("reason") for e in error.get("errors") or [] if isinstance(e, dict) and e.get("reason")]


def classify_drive_error(response: requests.Response) -> GoogleError:
    """Drive：429・403（userRateLimitExceeded / rateLimitExceeded）・5xx は一時的、それ以外の 4xx は待っても直らない。"""
    status = response.status_code
    reasons = _drive_reasons(response)
    reason = reasons[0] if reasons else None
    if status == 429 or status >= 500 or (status == 403 and DRIVE_TRANSIENT_403_REASONS & set(reasons)):
        return GoogleError(GoogleError.TRANSIENT, status, reason, _retry_after(response))
    return GoogleError(GoogleError.PERMANENT, status, reason)


def classify_docs_error(response: requests.Response) -> GoogleError:
    """Docs：429（RESOURCE_EXHAUSTED）・5xx は一時的、それ以外の 4xx は待っても直らない。"""
    status = response.status_code
    if status == 429 or status >= 500:
        return GoogleError(GoogleError.TRANSIENT, status, None, _retry_after(response))
    return GoogleError(GoogleError.PERMANENT, status, None)


def _search_query(job_id: str) -> str:
    if not _JOB_ID_RE.fullmatch(job_id or ""):
        raise ValueError("job_id の形が正しくありません")
    return f"appProperties has {{ key='job_id' and value='{job_id}' }} and trashed = false"


def _text_runs(content: list) -> list[dict]:
    """本文（表の中も含む）の文字の並び（textRun を持つ要素）を、順にすべて返す。"""
    runs = []
    for element in content or []:
        for item in (element.get("paragraph") or {}).get("elements") or []:
            if "textRun" in item:
                runs.append(item)
        for row in (element.get("table") or {}).get("tableRows") or []:
            for cell in row.get("tableCells") or []:
                runs.extend(_text_runs(cell.get("content")))
    return runs


class GoogleDocsPublisher:
    def __init__(self, client_id: str, client_secret: str, refresh_token: str, folder_id: str,
                 token_url: str = "https://oauth2.googleapis.com/token",
                 drive_base_url: str = "https://www.googleapis.com/drive/v3",
                 upload_base_url: str = "https://www.googleapis.com/upload/drive/v3",
                 docs_base_url: str = "https://docs.googleapis.com/v1",
                 session: requests.Session | None = None, clock=time.monotonic):
        self._client_id = client_id
        self._client_secret = client_secret
        self._refresh_token = refresh_token
        self._folder_id = folder_id
        self._token_url = token_url
        self._drive = drive_base_url.rstrip("/")
        self._upload = upload_base_url.rstrip("/")
        self._docs = docs_base_url.rstrip("/")
        self._session = session or requests.Session()
        self._clock = clock
        self._access_token: str | None = None
        self._expires_at = 0.0

    def __repr__(self) -> str:
        return "GoogleDocsPublisher(****)"

    # --- アクセストークン ---

    def _token(self, force: bool = False) -> str:
        if not force and self._access_token and self._clock() < self._expires_at:
            return self._access_token
        try:
            response = self._session.post(self._token_url, timeout=TOKEN_TIMEOUT, data={
                "grant_type": "refresh_token", "client_id": self._client_id,
                "client_secret": self._client_secret, "refresh_token": self._refresh_token,
            })
        except requests.RequestException:
            raise GoogleError(GoogleError.TRANSIENT, None, "token_network") from None
        if response.status_code != 200:
            try:
                error = (response.json() or {}).get("error")
            except ValueError:
                error = None
            if error == "invalid_grant":
                raise GoogleError(GoogleError.AUTH_EXPIRED, response.status_code, "invalid_grant")
            if response.status_code == 429 or response.status_code >= 500:
                raise GoogleError(GoogleError.TRANSIENT, response.status_code, "token", _retry_after(response))
            raise GoogleError(GoogleError.PERMANENT, response.status_code, f"token_{error or 'error'}")
        data = response.json()
        self._access_token = data["access_token"]
        self._expires_at = self._clock() + float(data.get("expires_in") or 3600) - TOKEN_REFRESH_MARGIN_SECONDS
        return self._access_token

    def _send(self, method: str, url: str, **kwargs) -> requests.Response:
        """アクセストークンを付けて送る。401 なら1回だけ取り直して送り直す。通信の失敗は例外のまま返す。"""
        for attempt in (1, 2):
            headers = dict(kwargs.pop("headers", {}) or {})
            headers["Authorization"] = f"Bearer {self._token(force=attempt == 2)}"
            response = self._session.request(method, url, headers=headers, **kwargs)
            if response.status_code != 401:
                return response
            kwargs["headers"] = {k: v for k, v in headers.items() if k != "Authorization"}
        # 取り直したトークンでも 401：許可が取り消されたとみなす
        raise GoogleError(GoogleError.AUTH_EXPIRED, 401, "unauthorized")

    # --- 作成 ---

    def create_document(self, draft: DocumentDraft, job_id: str) -> str:
        """Drive multipart アップロードで HTML を Google ドキュメントに変換して作る。作ったドキュメントの ID を返す。"""
        metadata = {
            "name": draft.name,
            "mimeType": GOOGLE_DOC_MIME,
            "parents": [self._folder_id],
            "appProperties": {"video_id": draft.video_id, "job_id": job_id},
            # 公開の札は動画 ID だけ（job_id など内部の値は入れない。設計書001-1 §5-1）
            "properties": {"video_id": draft.video_id},
        }
        boundary = f"docs-worker-{uuid.uuid4().hex}"
        body = (
            f"--{boundary}\r\nContent-Type: application/json; charset=UTF-8\r\n\r\n"
            f"{json.dumps(metadata, ensure_ascii=False)}\r\n"
            f"--{boundary}\r\nContent-Type: text/html; charset=UTF-8\r\n\r\n"
            f"{draft.html}\r\n--{boundary}--\r\n"
        ).encode("utf-8")
        url = f"{self._upload}/files?uploadType=multipart&fields=id&supportsAllDrives=true"
        try:
            response = self._send("POST", url, data=body, timeout=CREATE_TIMEOUT,
                                  headers={"Content-Type": f"multipart/related; boundary={boundary}"})
        except requests.RequestException:
            # 応答を受け取れなかった（タイムアウト・接続断）：作れたかどうか分からない
            raise GoogleError(GoogleError.TRANSIENT, None, "network", creation_unknown=True) from None
        if response.status_code >= 500:
            # 中継の機器が作成のあとに誤りを返すことがあるため、5xx は結果不明
            error = classify_drive_error(response)
            error.creation_unknown = True
            raise error
        if response.status_code != 200:
            raise classify_drive_error(response)
        try:
            document_id = response.json()["id"]
        except (ValueError, KeyError, TypeError):
            raise GoogleError(GoogleError.TRANSIENT, response.status_code, "no_id", creation_unknown=True) from None
        logger.info("Google ドキュメントを作りました: job_id=%s", job_id)
        return document_id

    # --- 仕上げ ---

    def _docs_batch_update(self, document_id: str, requests_body: list[dict],
                           required_revision_id: str | None = None) -> None:
        url = f"{self._docs}/documents/{document_id}:batchUpdate"
        body: dict = {"requests": requests_body}
        if required_revision_id:
            # 確かめた時点の版のときだけ反映させる（その後に別の更新が入っていたら Docs が断る）
            body["writeControl"] = {"requiredRevisionId": required_revision_id}
        try:
            response = self._send("POST", url, json=body, timeout=API_TIMEOUT)
        except requests.RequestException:
            raise GoogleError(GoogleError.TRANSIENT, None, "network") from None
        if response.status_code != 200:
            raise classify_docs_error(response)

    def _font_fix_requests(self, document_id: str) -> list[dict]:
        """字体が Noto Sans JP でない文字の並びを、太さを保ったまま Noto Sans JP に戻す要求を作る。

        太さを書かずに字体だけを指定すると、太さが 400 に戻って太字が消える（2026-11-29 実測）ので、
        太字の並びは 700 で指定する。読めなければページ設定の失敗と同じに扱う。
        """
        url = f"{self._docs}/documents/{document_id}"
        try:
            response = self._send("GET", url, params={"fields": "body.content"}, timeout=API_TIMEOUT)
        except requests.RequestException:
            raise GoogleError(GoogleError.TRANSIENT, None, "network") from None
        if response.status_code != 200:
            raise classify_docs_error(response)
        try:
            content = ((response.json() or {}).get("body") or {}).get("content") or []
        except (ValueError, AttributeError):
            raise GoogleError(GoogleError.TRANSIENT, response.status_code, "invalid_json") from None
        fixes = []
        for run in _text_runs(content):
            style = run.get("textRun", {}).get("textStyle") or {}
            family = (style.get("weightedFontFamily") or {}).get("fontFamily")
            if family == DOCUMENT_FONT or run.get("startIndex") is None or run.get("endIndex") is None:
                continue
            weight = (style.get("weightedFontFamily") or {}).get("weight") or 400
            if style.get("bold"):
                weight = max(weight, 700)
            fixes.append({"updateTextStyle": {
                "range": {"startIndex": run["startIndex"], "endIndex": run["endIndex"]},
                "textStyle": {"weightedFontFamily": {"fontFamily": DOCUMENT_FONT, "weight": weight}},
                "fields": "weightedFontFamily",
            }})
        if fixes:
            logger.warning("Drive の変換で字体が落ちていたので指定し直します（%d 箇所）", len(fixes))
        return fixes

    def _image_state(self, document_id: str) -> tuple[bool, str | None]:
        """文書にもう画像が入っているかと、確かめた時点の文書の版（revisionId）を返す。

        入れる画像はサムネイルだけなので、画像があれば挿入済みとみなす。版は、挿入をこの版のときだけ
        反映させる条件に使う（前に送った挿入が遅れて反映されても、画像が2枚にならないようにするため）。
        """
        url = f"{self._docs}/documents/{document_id}"
        try:
            response = self._send("GET", url, params={"fields": "revisionId,inlineObjects"}, timeout=API_TIMEOUT)
        except requests.RequestException:
            raise GoogleError(GoogleError.TRANSIENT, None, "network") from None
        if response.status_code != 200:
            raise classify_docs_error(response)
        try:
            data = response.json() or {}
            return bool(data.get("inlineObjects")), data.get("revisionId")
        except ValueError:
            raise GoogleError(GoogleError.TRANSIENT, response.status_code, "invalid_json") from None

    def _first_available_thumbnail(self, candidates: list[str]) -> str | None:
        for url in candidates:
            try:
                response = self._session.get(url, timeout=THUMBNAIL_CHECK_TIMEOUT)
            except requests.RequestException:
                continue
            if response.status_code == 200 and response.headers.get("Content-Type", "").startswith("image/"):
                return url
        return None

    def finish_layout(self, document_id: str, thumbnail_candidates: list[str]) -> bool:
        """ページ区切りなしにし、サムネイルを入れる。サムネイルを入れられたら True。

        ページ設定の失敗は GoogleError で知らせる。サムネイルだけの失敗は知らせず、False を返す（完成扱い）。
        """
        # Drive の HTML の変換は、ときどき字体の指定（Noto Sans JP）を丸ごと落として Arial にする
        # （2026-11-29 実測：29本中4本。大きさ・太字・行間・色は残る）。落ちた部分だけ、ページ設定と同じ更新で指定し直す
        requests_body = [{
            "updateDocumentStyle": {
                "documentStyle": {"documentFormat": {"documentMode": "PAGELESS"}},
                "fields": "documentFormat",
            }
        }] + self._font_fix_requests(document_id)
        self._docs_batch_update(document_id, requests_body)
        # 同じ文書へ2回呼ばれても画像は1枚だけにする（ページ設定は何度行っても同じ結果）。
        # 画像の有無を確かめた版を条件に挿入するので、前の挿入が遅れて反映されても、どちらか一方しか入らない
        thumbnail = None
        rejected_revision = None  # 挿入を断られたときに条件にしていた版（読み直して版が違えば、競合だったと分かる）
        for _ in range(THUMBNAIL_INSERT_ATTEMPTS):
            try:
                has_image, revision_id = self._image_state(document_id)
            except GoogleError as exc:
                if exc.kind == GoogleError.AUTH_EXPIRED:
                    raise
                # 画像の有無を確かめられないときは、二重に入れないよう画像の追加を見送る。
                # ページ設定は済んでいるので、サムネイルだけの失敗として完成扱いにする（§5-2）
                logger.warning("画像の有無を確かめられないので、サムネイルを見送ります（完成扱い）: %s", exc.error_code)
                return False
            if has_image:
                logger.info("サムネイルは挿入済みです（入れ直しません）")
                return True
            if rejected_revision is not None and revision_id == rejected_revision:
                # 版は変わっていない＝版の競合ではなかった。同じ挿入を繰り返さず、サムネイルだけの失敗として完成扱い
                logger.warning("サムネイルの挿入が断られ、版の競合でもなかったので見送ります（完成扱い）")
                return False
            if not revision_id:
                # 版が分からないと、古い状態に基づく挿入を防げない。二重に入れないよう見送る
                logger.warning("文書の版が分からないので、サムネイルを見送ります（完成扱い）")
                return False
            if thumbnail is None:
                thumbnail = self._first_available_thumbnail(thumbnail_candidates)
                if thumbnail is None:
                    logger.warning("サムネイルを取れませんでした（サムネイル無しで続けます）")
                    return False
            try:
                self._docs_batch_update(document_id, [{
                    "insertInlineImage": {
                        "location": {"index": 1},
                        "uri": thumbnail,
                        "objectSize": {"width": {"magnitude": THUMBNAIL_WIDTH_PT, "unit": "PT"}},
                    }
                }], required_revision_id=revision_id)
                return True
            except GoogleError as exc:
                if exc.kind == GoogleError.AUTH_EXPIRED:
                    raise
                if exc.kind == GoogleError.TRANSIENT:
                    # 429・5xx などは待てと言われている。すぐには再送せず、サムネイルだけの失敗として完成扱い（§5-2）
                    logger.warning("サムネイルの挿入が一時的な失敗だったので見送ります（完成扱い）: %s", exc.error_code)
                    return False
                if exc.status != 400:
                    # 403（権限）・404 などは版の競合ではない。再送せず、サムネイルだけの失敗として完成扱い（§5-2）
                    logger.warning("サムネイルの挿入が断られたので見送ります（完成扱い）: %s", exc.error_code)
                    return False
                # 400：古い requiredRevisionId に Docs が返す応答。版が本当に変わったかを、読み直した版で確かめる
                logger.info("サムネイルの挿入が 400 で断られたので、版が変わったかを読み直します: %s", exc.error_code)
                rejected_revision = revision_id
        logger.warning("サムネイルを入れられませんでした（完成扱い）")
        return False

    # --- 札（設計書001-1 §6-2） ---

    @staticmethod
    def _file_url_id(document_id: str) -> str:
        if not _DOCUMENT_ID_RE.fullmatch(document_id or ""):
            raise ValueError("document_id の形が正しくありません")
        return document_id

    def read_tags(self, document_id: str) -> DocumentTags:
        """見えない札（appProperties）全体と公開の札（properties）全体を読む。無ければ空の辞書。"""
        url = f"{self._drive}/files/{self._file_url_id(document_id)}"
        params = {"fields": "appProperties,properties", "supportsAllDrives": "true"}
        try:
            response = self._send("GET", url, params=params, timeout=API_TIMEOUT)
        except requests.RequestException:
            raise GoogleError(GoogleError.TRANSIENT, None, "network") from None
        if response.status_code != 200:
            raise classify_drive_error(response)
        try:
            data = response.json() or {}
        except ValueError:
            raise GoogleError(GoogleError.TRANSIENT, response.status_code, "invalid_json") from None
        return DocumentTags(private=dict(data.get("appProperties") or {}), public=dict(data.get("properties") or {}))

    def add_public_video_id(self, document_id: str, video_id: str) -> None:
        """公開の札 video_id だけを足す。名前・中身・appProperties は送らない。"""
        url = f"{self._drive}/files/{self._file_url_id(document_id)}"
        if not _VIDEO_ID_RE.fullmatch(video_id or ""):
            raise ValueError("video_id の形が正しくありません")
        params = {"fields": "id", "supportsAllDrives": "true"}
        try:
            response = self._send("PATCH", url, params=params, json={"properties": {"video_id": video_id}},
                                  timeout=API_TIMEOUT)
        except requests.RequestException:
            raise GoogleError(GoogleError.TRANSIENT, None, "network") from None
        if response.status_code != 200:
            raise classify_drive_error(response)

    # --- 照合 ---

    def find_document_by_job_id(self, job_id: str) -> SearchResult:
        """job_id が同じファイルを、全ページたどって探す。空の1ページ目だけで「無い」と決めない。"""
        params = {
            "q": _search_query(job_id),
            "fields": "nextPageToken,incompleteSearch,files(id,createdTime)",
            "pageSize": SEARCH_PAGE_SIZE,
            "spaces": "drive",
            "supportsAllDrives": "true",
            "includeItemsFromAllDrives": "true",
        }
        found: dict[str, FoundFile] = {}
        page_token = None
        while True:
            page_params = dict(params, **({"pageToken": page_token} if page_token else {}))
            try:
                response = self._send("GET", f"{self._drive}/files", params=page_params, timeout=API_TIMEOUT)
            except requests.RequestException:
                return SearchResult(SearchResult.UNKNOWN)
            except GoogleError as exc:
                if exc.kind == GoogleError.AUTH_EXPIRED:
                    raise
                return SearchResult(SearchResult.UNKNOWN, retry_after=exc.retry_after)
            if response.status_code != 200:
                # 429 などで「この秒数待て」と言われたら、次の照合までその秒数を守る
                return SearchResult(SearchResult.UNKNOWN, retry_after=_retry_after(response))
            try:
                data = response.json()
            except ValueError:
                return SearchResult(SearchResult.UNKNOWN)
            if data.get("incompleteSearch"):
                return SearchResult(SearchResult.UNKNOWN)
            for item in data.get("files") or []:
                if item.get("id"):
                    found[item["id"]] = FoundFile(item["id"], item.get("createdTime") or "")
            page_token = data.get("nextPageToken")
            if not page_token:
                break
        if found:
            files = tuple(sorted(found.values(), key=lambda f: (f.created_time, f.id)))
            return SearchResult(SearchResult.FOUND, files)
        return SearchResult(SearchResult.NOT_FOUND)
