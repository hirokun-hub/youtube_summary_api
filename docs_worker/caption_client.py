"""CaptionClient：字幕 API を1回呼び、結果を「取れた／待てと言われた／失敗」に分けて返す（設計書001 §6-2）。

字幕 API は HTTP 200 固定で success と error_code を返す。受け取った URL はそのまま渡さず、
検証済みの動画 ID から標準の URL を組み立てて渡す（字幕 API は m.youtube.com の形から ID を取り出せないため）。
"""

import logging

import requests

from docs_worker.models import CaptionResult
from docs_worker.youtube_url import canonical_watch_url

logger = logging.getLogger(__name__)

# api の締め切り（約30秒・最大でも約44秒）より少し長く待つ
CAPTION_TIMEOUT = (5, 75)
CLIENT_RATE_LIMITED = "CLIENT_RATE_LIMITED"
DEFAULT_RETRY_AFTER_SECONDS = 60
_METADATA_KEYS = ("title", "channel_name", "channel_id", "channel_follower_count", "upload_date", "duration",
                  "duration_string", "view_count", "like_count", "thumbnail_url", "description", "tags", "categories")


def _metadata(payload: dict) -> dict | None:
    meta = {k: payload.get(k) for k in _METADATA_KEYS if payload.get(k) is not None}
    return meta or None


class CaptionClient:
    def __init__(self, api_url: str, api_key: str, session: requests.Session | None = None):
        self._url = api_url
        self._api_key = api_key
        self._session = session or requests.Session()

    def __repr__(self) -> str:
        return "CaptionClient(****)"

    def fetch(self, video_id: str) -> CaptionResult:
        url = canonical_watch_url(video_id)
        try:
            response = self._session.post(self._url, json={"url": url}, timeout=CAPTION_TIMEOUT,
                                          headers={"X-API-KEY": self._api_key})
        except requests.RequestException as exc:
            logger.warning("字幕 API へつながりませんでした: %s", type(exc).__name__)
            return CaptionResult(kind=CaptionResult.TRANSIENT, error_code="CAPTION_API_NETWORK")
        if response.status_code >= 500:
            return CaptionResult(kind=CaptionResult.TRANSIENT, error_code=f"CAPTION_API_{response.status_code}")
        if response.status_code != 200:
            return CaptionResult(kind=CaptionResult.FAILED, error_code=f"CAPTION_API_{response.status_code}")
        try:
            payload = response.json()
        except ValueError:
            return CaptionResult(kind=CaptionResult.TRANSIENT, error_code="CAPTION_API_INVALID_JSON")
        if not isinstance(payload, dict):
            return CaptionResult(kind=CaptionResult.TRANSIENT, error_code="CAPTION_API_INVALID_JSON")

        if payload.get("success") and payload.get("transcript"):
            return CaptionResult(kind=CaptionResult.OK, payload=payload)
        error_code = payload.get("error_code") or "TRANSCRIPT_NOT_FOUND"
        if error_code == CLIENT_RATE_LIMITED:
            retry_after = payload.get("retry_after")
            seconds = int(retry_after) if isinstance(retry_after, (int, float)) and retry_after > 0 else DEFAULT_RETRY_AFTER_SECONDS
            return CaptionResult(kind=CaptionResult.WAIT, retry_after=seconds, error_code=error_code)
        # 失敗でも動画情報が返ってきたら保持する（失敗ドキュメントに使う）
        return CaptionResult(kind=CaptionResult.FAILED, payload=_metadata(payload), error_code=error_code)
