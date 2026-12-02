"""部品のあいだで受け渡す型（設計書001 §6-2）。業務規則は持たない。"""

import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

# 状態ページに出す理由の言葉（エラーの種類 → 日本語）
REASON_LABELS = {
    "TRANSCRIPT_DISABLED": "字幕が無効になっています",
    "TRANSCRIPT_NOT_FOUND": "字幕が見つかりません",
    "VIDEO_NOT_FOUND": "動画が見つかりません",
    "RATE_LIMITED": "YouTube に制限されました",
    "NETWORK_ERROR": "YouTube へつながりませんでした",
    "INTERNAL_ERROR": "字幕の取得中にエラーが起きました",
    "INVALID_URL": "URL の形が正しくありません",
    "QUOTA_EXCEEDED": "YouTube の利用枠が切れました",
    "SUMMARY_FAILED": "要約を作れませんでした",
    "SUMMARY_INVALID_OUTPUT": "要約の形が正しくありませんでした",
    "TRANSIENT_LIMIT": "一時的な失敗が続きました",
}


def reason_label(code: str | None) -> str:
    """エラーの種類を、人が読む理由の言葉にする。知らない種類はそのまま返す。"""
    if not code:
        return "不明"
    return REASON_LABELS.get(code, code)


def parse_retry_after(raw: str | None, now: datetime | None = None) -> int | None:
    """Retry-After の値を待つ秒数にする。RFC 9110 §10.2.3 の2つの形（秒数・HTTP 日時）を読む。読めなければ None。"""
    if not raw:
        return None
    text = raw.strip()
    if text.isdigit():
        return max(1, int(text))
    try:
        when = parsedate_to_datetime(text)
    except (TypeError, ValueError, IndexError):
        return None
    if when is None:
        return None
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    now = now or datetime.now(timezone.utc)
    return max(1, math.ceil((when - now).total_seconds()))


# --- 字幕 API（CaptionClient） ---

@dataclass(frozen=True)
class CaptionResult:
    """字幕 API を1回呼んだ結果。kind は ok / wait / failed / transient のどれか。"""
    kind: str
    payload: dict | None = None        # 字幕 API の応答（ok のとき。failed でも動画情報があれば入る）
    retry_after: int | None = None     # wait のとき
    error_code: str | None = None      # failed / transient のとき

    OK = "ok"
    WAIT = "wait"            # CLIENT_RATE_LIMITED（失敗に数えない）
    FAILED = "failed"        # 字幕の失敗（回数に数える）
    TRANSIENT = "transient"  # 字幕 API へ届かなかった等（回数に数えず後回し）


# --- 要約（Summarizer） ---

@dataclass(frozen=True)
class SummaryOutcome:
    """要約を1回頼んだ結果。kind は ok / exhausted / transient / failed のどれか。"""
    kind: str
    summary_markdown: str = ""
    overview: str = ""
    chapters: list[dict] = field(default_factory=list)
    usage: dict = field(default_factory=dict)   # トークン数（input / cached / cache_write / output）
    cost_usd: float = 0.0
    seconds: float = 0.0
    retry_after: int | None = None
    error_code: str | None = None

    OK = "ok"
    EXHAUSTED = "exhausted"  # 残高・利用上限切れ（一時停止）
    TRANSIENT = "transient"  # 一時的な失敗（回数に数えず後回し）
    FAILED = "failed"        # その他の失敗（回数に数える）


# --- ドキュメント（document_builder → GoogleDocsPublisher） ---

@dataclass(frozen=True)
class DocumentDraft:
    name: str
    html: str
    video_id: str
    thumbnail_candidates: list[str]


@dataclass(frozen=True)
class DocumentTags:
    """Drive のファイルの札（設計書001-1 §6-2）。private は appProperties、public は properties（無ければ空）。"""
    private: dict
    public: dict


@dataclass(frozen=True)
class FoundFile:
    id: str
    created_time: str  # RFC 3339（Drive の createdTime）


@dataclass(frozen=True)
class SearchResult:
    """Drive で job_id が同じファイルを探した結果。kind は found / not_found / unknown。"""
    kind: str
    files: tuple[FoundFile, ...] = ()
    retry_after: int | None = None  # unknown のとき、Google が「この秒数待て」と返した値（Retry-After）

    FOUND = "found"
    NOT_FOUND = "not_found"   # 全ページをたどり、incompleteSearch が false で、通信の失敗も無かった
    UNKNOWN = "unknown"       # 分からない（回数に数えず後回し）
