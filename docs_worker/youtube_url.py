"""受付用の URL → 動画ID（設計書001 §5-1）。

api の `_extract_video_id` と似ているが、「受付で断るかどうか」という別の判断のための部品なので共通化しない。
ホストを許可した一覧で確かめ、11桁の動画 ID を取り出せないものは断る。
"""

import re
from urllib.parse import parse_qs, urlsplit

_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
_WATCH_HOSTS = {"youtube.com", "www.youtube.com", "m.youtube.com"}
_SHORT_HOSTS = {"youtu.be"}
_PATH_PREFIXES = ("/shorts/", "/live/")


def _valid_id(candidate: str | None) -> str | None:
    if candidate and _VIDEO_ID_RE.fullmatch(candidate):
        return candidate
    return None


def extract_video_id(url: str) -> str | None:
    """YouTube の動画 URL から11桁の動画 ID を取り出す。受け付けない URL は None。"""
    if not isinstance(url, str):
        return None
    text = url.strip()
    if not text or len(text) > 2048:
        return None
    try:
        parts = urlsplit(text)
    except ValueError:
        return None
    if parts.scheme not in ("http", "https"):
        return None
    # user:pass@ 付きは断る（ホストの見せかけに使われるため）
    if "@" in parts.netloc:
        return None
    host = (parts.hostname or "").lower()
    path = parts.path

    if host in _SHORT_HOSTS:
        return _valid_id(path[1:] if path.startswith("/") else None)

    if host not in _WATCH_HOSTS:
        return None

    if path in ("/watch", "/watch/"):
        values = parse_qs(parts.query).get("v") or []
        return _valid_id(values[0]) if len(values) == 1 else None

    for prefix in _PATH_PREFIXES:
        if path.startswith(prefix):
            rest = path[len(prefix):].rstrip("/")
            return _valid_id(rest)
    return None


def canonical_watch_url(video_id: str) -> str:
    """検証済みの動画 ID から、字幕 API へ渡す標準の URL を組み立てる。"""
    if not _valid_id(video_id):
        raise ValueError("動画IDの形が正しくありません")
    return f"https://www.youtube.com/watch?v={video_id}"
