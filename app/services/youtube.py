# app/services/youtube.py

"""
このモジュールは、YouTubeに関連する外部APIとの連携や、
データ処理などのビジネスロジックを担当します。
"""

import logging
import os
import time
import re
import requests
from urllib.parse import urlunparse
from typing import NamedTuple

from youtube_transcript_api import (
    FetchedTranscript,
    YouTubeTranscriptApi,
    NoTranscriptFound,
    TranscriptsDisabled,
    YouTubeRequestFailed,
    RequestBlocked,
)

from app.models.schemas import SummaryResponse
from app.core import quota_tracker
from app.core.constants import (
    CONNECT_TIMEOUT_SECONDS,
    ERROR_CODE_TO_MESSAGE,
    ERROR_INTERNAL,
    ERROR_INVALID_URL,
    ERROR_METADATA_FAILED,
    ERROR_NETWORK_ERROR,
    ERROR_RATE_LIMITED,
    ERROR_TRANSCRIPT_DISABLED,
    ERROR_TRANSCRIPT_NOT_FOUND,
    ERROR_VIDEO_NOT_FOUND,
    MSG_INTERNAL_ERROR,
    MSG_QUOTA_EXCEEDED,
    MSG_INVALID_URL,
    MSG_METADATA_FAILED,
    MSG_SUCCESS,
    OEMBED_TIMEOUT_SECONDS,
    OEMBED_URL_TEMPLATE,
    QUOTA_COST_CHANNELS_LIST,
    QUOTA_COST_VIDEOS_LIST,
    READ_TIMEOUT_SECONDS,
    REQUEST_DEADLINE_SECONDS,
    SUMMARY_META_MAX_RETRIES,
    YOUTUBE_API_V3_CHANNELS_PART,
    YOUTUBE_API_V3_CHANNELS_URL,
    YOUTUBE_API_V3_RETRY_BASE_DELAY,
    YOUTUBE_API_V3_RETRY_STATUS_CODES,
    YOUTUBE_API_V3_VIDEOS_PART,
    YOUTUBE_API_V3_VIDEOS_URL,
    YOUTUBE_CATEGORY_MAP,
    YOUTUBE_THUMBNAIL_PRIORITY,
    YOUTUBE_WATCH_URL_TEMPLATE,
)

# このモジュール用のロガーを設定
logger = logging.getLogger(__name__)

_YT_REASON_QUOTA_EXCEEDED = "quotaExceeded"
_YT_REASON_FORBIDDEN = "forbidden"
_YT_REASON_ACCESS_NOT_CONFIGURED = "accessNotConfigured"


class _Deadline:
    """1リクエストがYouTubeとの通信に使ってよい時間の締め切り。

    責務:
        「あと何秒使えるか」に答えるだけ。通信そのものは行わない。

    限界:
        DNSの名前解決（getaddrinfo）は途中で割り込めないため、この締め切りでは打ち切れない。
        glibcの上限は timeout:5 × attempts:2 = 10秒。締め切り後に新規通信は開始しないので、
        超過は「締め切り直前に始まった最後の1通信ぶん」に限られ、APIの応答時間は通常の障害
        パターンなら最大約44秒に収まる（読取タイムアウトの性質上ハード上限ではない）。
        n8n側はこれより十分長い90秒待つ。
    """

    def __init__(self, budget_seconds: float) -> None:
        self._expires_at = time.monotonic() + budget_seconds

    def remaining(self) -> float:
        return self._expires_at - time.monotonic()

    def expired(self) -> bool:
        return self.remaining() <= 0

    def timeout_tuple(self, read_cap: float = READ_TIMEOUT_SECONDS) -> tuple[float, float]:
        """このリクエストが今すぐ使ってよい (接続, 読取) の timeout。

        規約:
            - 接続・読取の両方を残り時間以下にする（片方だけだと超過しうる）。
            - 残り時間が 0 以下なら通信させず requests.Timeout を投げる
              （0 以下を requests に渡すと無制限待ちになる事故を、そもそも通信しないことで防ぐ）。
            - read_cap は読取上限。既定は READ_TIMEOUT_SECONDS。oEmbed は OEMBED_TIMEOUT_SECONDS を渡す。

        全経路（メタデータAPI・oEmbed・字幕）がこの1関数を使い、timeout の作り方を一本化する。
        """
        remaining = self.remaining()
        if remaining <= 0:
            raise requests.exceptions.Timeout("リクエスト全体の締め切りを超過しました")
        return (min(CONNECT_TIMEOUT_SECONDS, remaining), min(read_cap, remaining))


class _TimeoutSession(requests.Session):
    """通信ごとに、締め切りの残り時間から timeout を計算し直す Session。

    なぜ必要か:
        youtube-transcript-api は self._http_client.get(url) / .post(url) を timeout 無しで呼ぶ。
        素の Session を渡すと無制限に待つ（2026-07-09 のDNS障害で長時間待った原因）。

    なぜ通信ごとに判定・計算し直すのか:
        1本の字幕取得は3通信（list() が2通信 ＋ fetch() が1通信）で、list() の内部だけでも
        2通信が連続する。生成時に一度だけ timeout を決めて使い回すと、1本目で締め切りが
        切れても2本目が始まってしまう。request() のたびに timeout_tuple() を呼ぶことで
        「締め切り後に新規通信を開始しない」をライブラリ内部の全通信に一律で効かせる。

    なぜ setdefault ではなく上書きか:
        setdefault だと、将来のライブラリが自前で timeout を渡した場合に上書きされず、
        締め切りを超える通信を許してしまう。締め切りを「契約」として必ず効かせる。
    """

    def __init__(self, deadline: "_Deadline") -> None:
        super().__init__()
        self._deadline = deadline

    def request(self, *args, **kwargs):
        # timeout_tuple() は期限切れなら requests.Timeout を投げる。これは
        # get_summary_data の except requests.exceptions.RequestException で捕まり
        # ERROR_NETWORK_ERROR になる（ライブラリはこの例外を飲み込まない）。
        kwargs["timeout"] = self._deadline.timeout_tuple()
        return super().request(*args, **kwargs)


class ApiCallResult(NamedTuple):
    """単一 API 呼び出しの結果を表す。"""
    data: dict | None
    error_code: str | None
    is_retryable_failure: bool


class FetchMetadataResult(NamedTuple):
    """メタデータ取得処理の結果を表す。"""
    metadata: dict | None
    error_code: str | None
    should_fallback: bool


def _extract_api_error_reason(error_body: dict | None) -> str | None:
    """YouTube Data API v3 のエラーレスポンスから reason を抽出する。"""
    if not isinstance(error_body, dict):
        return None
    errors = error_body.get("error", {}).get("errors", [])
    if errors and isinstance(errors[0], dict):
        return errors[0].get("reason")
    return None


def _classify_api_error(status_code: int, error_body: dict | None) -> str:
    """YouTube Data API v3 の 4xx エラーを内部 error_code に分類する。"""
    reason = _extract_api_error_reason(error_body)

    if status_code == 403:
        if reason == _YT_REASON_QUOTA_EXCEEDED:
            return ERROR_RATE_LIMITED
        if reason == _YT_REASON_FORBIDDEN:
            return ERROR_VIDEO_NOT_FOUND
        if reason == _YT_REASON_ACCESS_NOT_CONFIGURED:
            return ERROR_INTERNAL
        return ERROR_INTERNAL
    if status_code == 404:
        return ERROR_VIDEO_NOT_FOUND
    if 400 <= status_code < 500:
        return ERROR_INTERNAL
    return ERROR_INTERNAL


def _call_youtube_api_with_retry(url: str, params: dict, deadline: _Deadline) -> ApiCallResult:
    """YouTube Data API をリトライ付きで呼び出す。

    締め切り (deadline) を各試行の直前に確認し、切れていれば通信せず retryable failure として
    打ち切る。通信の timeout も締め切りの残り時間から作るため、リクエスト全体の時間が保証される。
    リトライ回数は /summary 専用の SUMMARY_META_MAX_RETRIES を使う（/search とは分離）。
    """
    for attempt in range(SUMMARY_META_MAX_RETRIES + 1):
        if deadline.expired():
            logger.warning("締め切り超過のため YouTube API 呼び出しを打ち切ります")
            return ApiCallResult(data=None, error_code=None, is_retryable_failure=True)

        try:
            response = requests.get(url, params=params, timeout=deadline.timeout_tuple())
        except requests.exceptions.RequestException:
            if attempt >= SUMMARY_META_MAX_RETRIES:
                logger.warning("YouTube API request failed after retry exhaustion due to network error.")
                return ApiCallResult(data=None, error_code=None, is_retryable_failure=True)

            delay = YOUTUBE_API_V3_RETRY_BASE_DELAY * (2 ** attempt)
            logger.warning("YouTube API network error. retry_in=%s", delay)
            time.sleep(delay)
            continue

        if response.status_code == 200:
            try:
                return ApiCallResult(data=response.json(), error_code=None, is_retryable_failure=False)
            except ValueError:
                logger.error("YouTube API returned invalid JSON. status_code=200")
                return ApiCallResult(data=None, error_code=ERROR_INTERNAL, is_retryable_failure=False)

        if response.status_code in YOUTUBE_API_V3_RETRY_STATUS_CODES:
            if attempt >= SUMMARY_META_MAX_RETRIES:
                logger.warning(
                    "YouTube API retryable error persisted after retries. status_code=%s",
                    response.status_code,
                )
                return ApiCallResult(data=None, error_code=None, is_retryable_failure=True)

            delay = YOUTUBE_API_V3_RETRY_BASE_DELAY * (2 ** attempt)
            logger.warning(
                "YouTube API retryable error. status_code=%s retry_in=%s",
                response.status_code,
                delay,
            )
            time.sleep(delay)
            continue

        error_body = None
        try:
            error_body = response.json()
        except ValueError:
            error_body = None

        error_code = _classify_api_error(response.status_code, error_body)
        reason = _extract_api_error_reason(error_body)
        logger.warning(
            "YouTube API non-retryable error. status_code=%s reason=%s",
            response.status_code,
            reason,
        )
        return ApiCallResult(data=None, error_code=error_code, is_retryable_failure=False)

    # for ループ内の全パスで return/continue するためここには到達しない
    raise AssertionError("unreachable")  # pragma: no cover


def _parse_iso8601_duration(duration_str: str | None) -> int | None:
    """ISO 8601 duration 文字列を秒数に変換する。"""
    if not duration_str:
        return None

    match = re.fullmatch(
        r"P(?:(?P<days>\d+)D)?(?:T(?:(?P<hours>\d+)H)?(?:(?P<minutes>\d+)M)?(?:(?P<seconds>\d+)S)?)?",
        duration_str,
    )
    if not match:
        return None

    days = match.group("days")
    hours = match.group("hours")
    minutes = match.group("minutes")
    seconds = match.group("seconds")
    if days is None and hours is None and minutes is None and seconds is None:
        return None

    total_seconds = 0
    total_seconds += int(days) * 86400 if days else 0
    total_seconds += int(hours) * 3600 if hours else 0
    total_seconds += int(minutes) * 60 if minutes else 0
    total_seconds += int(seconds) if seconds else 0
    return total_seconds


def _format_duration_string(total_seconds: int | None) -> str | None:
    """秒数を H:MM:SS または M:SS 形式に変換する。"""
    if total_seconds is None:
        return None

    hours, remainder = divmod(total_seconds, 3600)
    minutes, seconds = divmod(remainder, 60)
    if hours >= 1:
        return f"{hours}:{minutes:02d}:{seconds:02d}"
    return f"{minutes}:{seconds:02d}"


def _select_best_thumbnail(thumbnails: dict | None) -> str | None:
    """thumbnails dict から優先順位に従ってURLを1つ選ぶ。"""
    if not thumbnails:
        return None

    for key in YOUTUBE_THUMBNAIL_PRIORITY:
        candidate = thumbnails.get(key)
        if not isinstance(candidate, dict):
            continue
        url = candidate.get("url")
        if url:
            return url
    return None


def _to_int_or_none(value: str | None) -> int | None:
    """文字列数値を int に変換し、失敗時は None を返す。"""
    if value is None:
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _build_metadata_from_youtube_api(video_data: dict, channel_data: dict | None, video_id: str) -> dict:
    """YouTube Data API v3 レスポンスからメタデータ dict を構築する。"""
    snippet = video_data.get("snippet", {})
    content_details = video_data.get("contentDetails", {})
    statistics = video_data.get("statistics", {})

    duration_seconds = _parse_iso8601_duration(content_details.get("duration"))

    category_id = snippet.get("categoryId")
    categories = None
    if category_id is not None:
        categories = [YOUTUBE_CATEGORY_MAP.get(category_id, category_id)]

    channel_follower_count = None
    if isinstance(channel_data, dict):
        channel_statistics = channel_data.get("statistics", {})
        hidden_subscriber_count = channel_statistics.get("hiddenSubscriberCount")
        if hidden_subscriber_count is not True:
            channel_follower_count = _to_int_or_none(channel_statistics.get("subscriberCount"))

    published_at = snippet.get("publishedAt")
    upload_date = None
    if isinstance(published_at, str) and len(published_at) >= 10:
        upload_date = published_at[:10]

    return {
        "title": snippet.get("title"),
        "channel_name": snippet.get("channelTitle"),
        "channel_id": snippet.get("channelId"),
        "channel_follower_count": channel_follower_count,
        "upload_date": upload_date,
        "duration": duration_seconds,
        "duration_string": _format_duration_string(duration_seconds),
        "view_count": _to_int_or_none(statistics.get("viewCount")),
        "like_count": _to_int_or_none(statistics.get("likeCount")),
        "thumbnail_url": _select_best_thumbnail(snippet.get("thumbnails")),
        "description": snippet.get("description"),
        "tags": snippet.get("tags"),
        "categories": categories,
        "webpage_url": YOUTUBE_WATCH_URL_TEMPLATE.format(video_id=video_id),
    }


def _fetch_metadata_youtube_api(video_id: str, deadline: _Deadline) -> FetchMetadataResult:
    """YouTube Data API v3 からメタデータを取得する。"""
    youtube_api_key = os.getenv("YOUTUBE_API_KEY")
    if not youtube_api_key:
        logger.error("YOUTUBE_API_KEY が設定されていません")
        return FetchMetadataResult(metadata=None, error_code=ERROR_INTERNAL, should_fallback=False)

    videos_result = _call_youtube_api_with_retry(
        YOUTUBE_API_V3_VIDEOS_URL,
        {
            "part": YOUTUBE_API_V3_VIDEOS_PART,
            "id": video_id,
            "key": youtube_api_key,
        },
        deadline,
    )

    if videos_result.error_code:
        return FetchMetadataResult(metadata=None, error_code=videos_result.error_code, should_fallback=False)

    if videos_result.is_retryable_failure:
        return FetchMetadataResult(metadata=None, error_code=None, should_fallback=True)

    # videos.list 成功 → quota 計上（in-memory + quota_state + ContextVar）
    quota_tracker.add_units(QUOTA_COST_VIDEOS_LIST)

    items = (videos_result.data or {}).get("items", [])
    if not items:
        return FetchMetadataResult(metadata=None, error_code=ERROR_VIDEO_NOT_FOUND, should_fallback=False)

    video_data = items[0]
    channel_id = video_data.get("snippet", {}).get("channelId")

    channel_data = None
    if channel_id:
        channels_result = _call_youtube_api_with_retry(
            YOUTUBE_API_V3_CHANNELS_URL,
            {
                "part": YOUTUBE_API_V3_CHANNELS_PART,
                "id": channel_id,
                "key": youtube_api_key,
            },
            deadline,
        )
        if channels_result.data:
            # channels.list 成功 → quota 計上
            quota_tracker.add_units(QUOTA_COST_CHANNELS_LIST)
            channel_items = channels_result.data.get("items", [])
            channel_data = channel_items[0] if channel_items else None

    metadata = _build_metadata_from_youtube_api(video_data, channel_data, video_id)
    return FetchMetadataResult(metadata=metadata, error_code=None, should_fallback=False)


def _resolve_error_message(error_code: str) -> str:
    """YouTube API 起因の error_code を message に変換する。"""
    if error_code == ERROR_RATE_LIMITED:
        return MSG_QUOTA_EXCEEDED
    return ERROR_CODE_TO_MESSAGE.get(error_code, MSG_INTERNAL_ERROR)


# YouTubeの動画URLから11桁の動画IDを取り出す。
# 対応形式: youtu.be / watch?v= / embed / v / e / shorts / live
# 変更理由: YouTubeがURL形式を追加したとき。変更はここだけで完結する。
_VIDEO_ID_IN_URL = re.compile(
    r"(?:https?://)?(?:www\.)?"
    r"(?:youtube\.com/(?:shorts/|live/|embed/|v/|e/|\S*?[?&]v=)"
    r"|youtu\.be/)"
    r"([a-zA-Z0-9_-]{11})"
    r"(?=$|[?&#])"   # 動画IDの直後は 終端 か クエリ/フラグメント区切り(? & #) でなければならない
)


def _extract_video_id(url: str) -> str | None:
    """YouTubeの動画URLから動画IDを取り出す。YouTubeのURLでないものは None を返す。

    なぜ先頭一致（match）で、search ではないのか:
        re.search は文字列の「どこかに」YouTubeリンクがあれば拾ってしまう。
        `https://example.com/x?u=https://youtu.be/ID` のような、URLとしては正しいが
        YouTube以外のリンクの中に別のYouTubeリンクが埋まった入力でも、search だと
        埋め込まれた動画IDを抽出し、黙って無関係の動画を要約してしまう（US-8 に反する）。
        match は先頭が YouTube のURLとして一致しなければ None を返すので、これを防げる。

    なぜ動画IDの後方境界（正規表現の (?=$|[?&#])）が要るのか:
        match でも、ID の後ろを検証しないと `youtu.be/dQw4w9WgXcQextra` や
        `youtu.be/dQw4w9WgXcQ/garbage` の先頭11桁を拾い、末尾のゴミを無視して
        別動画 dQw4w9WgXcQ を処理してしまう。境界で、ID直後が終端か `? & #` でなければ
        None にする（`/` は含めない＝スラッシュ＋ゴミも弾く）（US-8）。

    長さ・空白の門番を置かない理由:
        受け口は schemas.py の `url: HttpUrl` なので、ここに届く url は必ずURLの形をしている。
        空白・改行を含む完全に壊れた入力は、この関数に届く前に Pydantic が HTTP 422 で弾く。
        長さ・空白判定はそれと重複するため持たせない。
    """
    match = _VIDEO_ID_IN_URL.match(url.strip())
    return match.group(1) if match else None


def _has_usable_transcript(transcript_text: str | None) -> bool:
    """要約に使える中身があるか。空文字列や空白だけのものは使えないと判断する。"""
    return bool(transcript_text and transcript_text.strip())


_PREFERRED_TRANSCRIPT_LANGUAGE = "ja"


def _order_japanese_first(transcript_list) -> list:
    """字幕の候補を「日本語の手動 → 日本語の自動 → 残り（元の順）」に並べ替える。通信はしない。"""
    tracks = list(transcript_list)

    def is_japanese(track) -> bool:
        return str(getattr(track, "language_code", "")).split("-")[0] == _PREFERRED_TRANSCRIPT_LANGUAGE

    ja_manual = [t for t in tracks if is_japanese(t) and not t.is_generated]
    ja_generated = [t for t in tracks if is_japanese(t) and t.is_generated]
    rest = [t for t in tracks if not is_japanese(t)]
    return ja_manual + ja_generated + rest


def _fetch_any_available_transcript(
    video_id: str, deadline: _Deadline
) -> FetchedTranscript | None:
    """動画に付いている字幕を1本取得する。日本語を優先し、無ければ言語は問わない。

    責務:
        「どの字幕を使うか」の選択だけを担う。取得中の失敗は例外のまま呼び出し元へ返す。

    選択規則:
        TranscriptList は 手動作成字幕 → 自動生成字幕 の順に並ぶ。
        試す順は「日本語（ja）の手動 → 日本語の自動 → 残りは TranscriptList の順」。
        並べ替えは list() の結果の中だけで行うので、通信回数（list() の2通信＋試した字幕の fetch()）は増えない。
        その順に取得し、本文のある字幕が見つかった時点で採用する。
        候補が0行、または全行が空白だけでも、締め切りが残っていれば次の候補を試す。
        これにより「1本目が空で2本目が正常」な動画でも取りこぼさない（US-4）。

    時間の上限:
        _TimeoutSession に deadline を渡すことで、ライブラリ内部の各HTTP呼び出しの
        直前に、残り時間から timeout を計算し直す。渡さないと無制限に待つ。

    戻り値:
        中身のある字幕。使える字幕が1本も無い / リストが空だった場合は None。

    例外:
        TranscriptsDisabled       — 字幕が1本も無い（ライブラリが送出）
        RequestBlocked 等         — YouTube側の制限（ライブラリが送出）
        requests.RequestException — 接続失敗・タイムアウト
    """
    http_client = _TimeoutSession(deadline)
    transcript_list = YouTubeTranscriptApi(http_client=http_client).list(video_id)
    for transcript in _order_japanese_first(transcript_list):
        if deadline.expired():
            break
        fetched = transcript.fetch()
        # 0行の空トラックだけでなく、全行が空白だけのトラックも「使えない」として飛ばす。
        # to_raw_data() は行が1件でもあれば truthy になり、後段でタイムスタンプを付けると
        # "[00:00:00]   " のように _has_usable_transcript が誤って True になるため、ここで弾く。
        if any(str(row.get("text", "")).strip() for row in fetched.to_raw_data()):
            return fetched
    return None


def _fetch_metadata_oembed(video_id: str, deadline: _Deadline) -> dict | None:
    """oEmbed APIでフォールバック用の最低限メタデータを取得する。失敗時はNoneを返す。"""
    if deadline.expired():
        logger.warning("締め切り超過のため oEmbed 取得を行いません: video_id=%s", video_id)
        return None

    normalized_url = urlunparse(('https', 'www.youtube.com', '/watch', '', f'v={video_id}', ''))
    oembed_url = OEMBED_URL_TEMPLATE.format(url=normalized_url)
    try:
        resp = requests.get(oembed_url, timeout=deadline.timeout_tuple(OEMBED_TIMEOUT_SECONDS))
        resp.raise_for_status()
        data = resp.json()
        return {
            "title": data.get("title"),
            "channel_name": data.get("author_name"),
            "thumbnail_url": data.get("thumbnail_url"),
        }
    except Exception:
        logger.warning(f"oEmbed APIによるメタデータ取得にも失敗: video_id={video_id}")
        return None


def get_summary_data(video_url: str) -> SummaryResponse:
    """
    指定されたYouTube動画URLからメタデータと文字起こしを取得し、
    SummaryResponseオブジェクトとして返します。

    処理順序:
    1. URLから動画IDを抽出
    2. YouTube Data API v3でメタデータを取得（5xx/ネットワーク時のみoEmbedにフォールバック）
    3. youtube-transcript-apiで字幕を取得（言語は問わない）
    4. レスポンスを組み立てて返す

    時間の上限:
        先頭で _Deadline(REQUEST_DEADLINE_SECONDS) を作り、YouTubeへの全通信に渡す。
        締め切りを過ぎたら新規通信を開始しないため、n8n側のHTTPタイムアウト(90秒)に
        収まる時間で必ず応答を返す（字幕が取れた実行を n8n が打ち切らないようにするため）。
    """
    logger.info("動画情報の取得処理を開始")
    deadline = _Deadline(REQUEST_DEADLINE_SECONDS)

    # --- 1. URLから動画IDを抽出 ---
    video_id = _extract_video_id(video_url)
    if not video_id:
        logger.warning("URLから動画IDを抽出できませんでした")
        return SummaryResponse(
            success=False,
            message=MSG_INVALID_URL,
            error_code=ERROR_INVALID_URL,
        )
    logger.info("動画ID抽出成功: video_id=%s", video_id)

    # --- 2. メタデータ取得（YouTube Data API v3 → oEmbed フォールバック） ---
    metadata = {}
    started = time.perf_counter()
    metadata_fetch_result = _fetch_metadata_youtube_api(video_id, deadline)
    logger.info(
        "メタデータ取得: %.2f秒 fallback=%s",
        time.perf_counter() - started,
        metadata_fetch_result.should_fallback,
    )
    api_failed = False

    if metadata_fetch_result.error_code and not metadata_fetch_result.should_fallback:
        return SummaryResponse(
            success=False,
            message=_resolve_error_message(metadata_fetch_result.error_code),
            error_code=metadata_fetch_result.error_code,
        )

    if metadata_fetch_result.should_fallback:
        api_failed = True
        oembed_data = _fetch_metadata_oembed(video_id, deadline)
        if oembed_data is not None:
            metadata = oembed_data
        else:
            logger.warning("メタデータ取得に全て失敗: video_id=%s", video_id)
    else:
        metadata = metadata_fetch_result.metadata or {}

    # --- 3. 字幕取得（言語は問わない） ---
    transcript_text = None
    transcript_language = None
    is_generated = None
    transcript_error_code = None

    if deadline.expired():
        # 締め切りを使い切った状態で通信を始めても無意味なので、理由をネットワーク障害として返す
        logger.error("締め切り超過のため字幕取得を行いません: video_id=%s", video_id)
        transcript_error_code = ERROR_NETWORK_ERROR
    else:
        # 最も計測したいのは失敗時なので、try/finally で「必ず」所要秒数を残す
        started = time.perf_counter()
        fetched = None
        try:
            fetched = _fetch_any_available_transcript(video_id, deadline)
            if fetched is not None:
                transcript_language = fetched.language_code
                is_generated = fetched.is_generated
                transcript_lines = [
                    f"[{int(elem['start']//3600):02d}:{int(elem['start']%3600//60):02d}:{int(elem['start']%60):02d}] {elem['text']}"
                    for elem in fetched.to_raw_data()
                ]
                transcript_text = "\n".join(transcript_lines)

        except NoTranscriptFound:
            # 防御的に残す（後方互換）。新方式は list() で全トラックを走査し find_transcript(languages)
            # を使わないため、通常発生しない。空トラックは _fetch_any_available_transcript が飛ばし、
            # 使える字幕が無ければ None → 下の成功判定で TRANSCRIPT_NOT_FOUND になる。
            logger.warning("要求言語の字幕が見つかりませんでした: video_id=%s", video_id)
            transcript_error_code = ERROR_TRANSCRIPT_NOT_FOUND
        except TranscriptsDisabled:
            logger.warning("字幕機能が無効化されています: video_id=%s", video_id)
            transcript_error_code = ERROR_TRANSCRIPT_DISABLED
        except RequestBlocked:
            # IpBlocked(429)・ボット検知ブロックが該当。「待てば直る」制限
            logger.warning("YouTube側からブロックされました: video_id=%s", video_id)
            transcript_error_code = ERROR_RATE_LIMITED
        except YouTubeRequestFailed:
            # YouTube側の一般的なHTTPエラー(500/4xx)。制限とは別物なので待っても直らない
            logger.error("YouTube側のHTTPエラー: video_id=%s", video_id, exc_info=True)
            transcript_error_code = ERROR_INTERNAL
        except requests.exceptions.RequestException:
            logger.error("YouTubeへの接続に失敗: video_id=%s", video_id, exc_info=True)
            transcript_error_code = ERROR_NETWORK_ERROR
        except Exception:
            logger.error("字幕取得中に予期せぬエラー: video_id=%s", video_id, exc_info=True)
            transcript_error_code = ERROR_INTERNAL
        finally:
            logger.info(
                "字幕取得: %.2f秒 language=%s 自動生成=%s",
                time.perf_counter() - started,
                getattr(fetched, "language_code", None),   # 失敗時は None
                getattr(fetched, "is_generated", None),
            )

    # --- 4. レスポンス組み立て ---
    success = _has_usable_transcript(transcript_text)

    if success:
        if api_failed:
            error_code = ERROR_METADATA_FAILED
            message = MSG_METADATA_FAILED
        else:
            error_code = None
            message = MSG_SUCCESS
    else:
        # 例外は起きなかったが中身が空だった場合を拾う
        if transcript_error_code is None:
            transcript_error_code = ERROR_TRANSCRIPT_NOT_FOUND

        error_code = transcript_error_code
        message = ERROR_CODE_TO_MESSAGE.get(error_code, MSG_INTERNAL_ERROR)

    return SummaryResponse(
        success=success,
        message=message,
        error_code=error_code,
        title=metadata.get("title"),
        channel_name=metadata.get("channel_name"),
        channel_id=metadata.get("channel_id"),
        channel_follower_count=metadata.get("channel_follower_count"),
        upload_date=metadata.get("upload_date"),
        duration=metadata.get("duration"),
        duration_string=metadata.get("duration_string"),
        view_count=metadata.get("view_count"),
        like_count=metadata.get("like_count"),
        thumbnail_url=metadata.get("thumbnail_url"),
        description=metadata.get("description"),
        tags=metadata.get("tags"),
        categories=metadata.get("categories"),
        webpage_url=metadata.get("webpage_url"),
        transcript=transcript_text,
        transcript_language=transcript_language,
        is_generated=is_generated,
    )
