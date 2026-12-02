"""テストケース Y-33〜Y-45: 字幕取得の言語非依存化・締め切り・失敗理由の明確化。

対象設計書: docs/specs/2026-07-10_youtube-transcription-failure-reporting.md (n8n リポジトリ)
  - Step 2: URL抽出に live/ を追加
  - Step 3: URL抽出を先頭一致（re.match）＋動画ID後方境界にする
  - Step 4: 空の字幕を失敗と判定する
  - Step 5: 字幕取得を言語非依存にし、タイムアウトを内蔵する
  - Step 6: NETWORK_ERROR の追加と VIDEO_NOT_FOUND 上書きの削除
  - Step 7: リクエスト全体の締め切り（30秒）
"""

from unittest.mock import MagicMock, patch

import pytest
import requests

from app.core.constants import (
    CONNECT_TIMEOUT_SECONDS,
    ERROR_INTERNAL,
    ERROR_NETWORK_ERROR,
    ERROR_RATE_LIMITED,
    ERROR_TRANSCRIPT_DISABLED,
    ERROR_TRANSCRIPT_NOT_FOUND,
    ERROR_VIDEO_NOT_FOUND,
    MSG_NETWORK_ERROR,
    OEMBED_TIMEOUT_SECONDS,
    READ_TIMEOUT_SECONDS,
    REQUEST_DEADLINE_SECONDS,
)
from app.services.youtube import (
    _Deadline,
    _TimeoutSession,
    _extract_video_id,
    _fetch_any_available_transcript,
    _has_usable_transcript,
    get_summary_data,
)


VALID_URL = "https://www.youtube.com/watch?v=dQw4w9WgXcQ"
VIDEO_ID = "dQw4w9WgXcQ"


def _resp(status_code: int, payload: dict):
    response = MagicMock()
    response.status_code = status_code
    response.json.return_value = payload
    response.raise_for_status.return_value = None
    return response


def _track(language_code: str, is_generated: bool, rows: list[dict]):
    """TranscriptList を反復して得られる Transcript のモックを作る。"""
    fetched = MagicMock()
    fetched.language_code = language_code
    fetched.is_generated = is_generated
    fetched.to_raw_data.return_value = rows

    track = MagicMock()
    track.language_code = language_code
    track.is_generated = is_generated
    track.fetch.return_value = fetched
    return track


ROWS_OK = [{"text": "こんにちは", "start": 0.0, "duration": 1.5}]
ROWS_EMPTY: list[dict] = []
ROWS_BLANK = [{"text": "   ", "start": 0.0, "duration": 1.5}]


# =========================================================
# Step 2 / Y-33: URL抽出に live/ を追加する
# =========================================================

@pytest.mark.parametrize("url,expected_id", [
    ("https://www.youtube.com/live/ktpKOuWAbO8?si=RyX-pEXs2P-Kxn8o", "ktpKOuWAbO8"),
    ("https://youtu.be/gAWbvEwUoiI?si=_D-clfP_RXyAi3lW", "gAWbvEwUoiI"),
    ("https://www.youtube.com/watch?v=gAWbvEwUoiI", "gAWbvEwUoiI"),
    ("https://www.youtube.com/shorts/abcdefghijk", "abcdefghijk"),
    ("https://example.com/notyoutube", None),
])
def test_y33_extract_video_id_supports_live(url, expected_id):
    """ライブ配信アーカイブ（live/）を含む各URL形式から動画IDを抽出する。"""
    assert _extract_video_id(url) == expected_id


# =========================================================
# Step 3 / Y-34: 先頭一致（re.match）＋動画IDの後方境界
# =========================================================

@pytest.mark.parametrize("url,expected_id", [
    # 前後の空白は strip() で許容する
    ("  https://youtu.be/gAWbvEwUoiI  ", "gAWbvEwUoiI"),
    # 先頭がYouTubeでない（埋め込まれた別動画を拾わない）
    ("https://example.com/x?u=https://youtu.be/gAWbvEwUoiI", None),
    # 動画IDの末尾にゴミ（後方境界が拒否する）
    ("https://youtu.be/dQw4w9WgXcQextra", None),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQevil", None),
    # 汎用パターン削除により不一致
    ("https://youtube.com/foo/bar/dQw4w9WgXcQjunk", None),
    # 動画ID直後のスラッシュ＋ゴミ（境界に / を含めないため拒否）
    ("https://youtu.be/dQw4w9WgXcQ/not-a-valid-path", None),
    ("https://www.youtube.com/watch?v=dQw4w9WgXcQ/garbage", None),
    ("https://example.com/notyoutube", None),
    # live は通る（Step 2）
    ("https://www.youtube.com/live/ktpKOuWAbO8?si=xxx", "ktpKOuWAbO8"),
])
def test_y34_extract_video_id_is_prefix_anchored(url, expected_id):
    """URL先頭がYouTubeでない入力・IDの後ろにゴミが続く入力は None を返す（US-8）。"""
    assert _extract_video_id(url) == expected_id


# =========================================================
# Step 4 / Y-35: 使える字幕かどうかの判定
# =========================================================

@pytest.mark.parametrize("transcript_text,expected", [
    (None, False),
    ("", False),
    ("   \n  ", False),
    ("[00:00:01] こんにちは", True),
])
def test_y35_has_usable_transcript(transcript_text, expected):
    """空文字列・空白のみ・None は「使えない字幕」と判定する。"""
    assert _has_usable_transcript(transcript_text) is expected


@patch("app.services.youtube.requests.get")
@patch("app.services.youtube.YouTubeTranscriptApi")
def test_y35b_empty_transcript_is_failure(
    mock_ytt_class, mock_get, youtube_api_v3_video_response, youtube_api_v3_channel_response
):
    """例外は起きず字幕が1本も使えなかった場合は TRANSCRIPT_NOT_FOUND になる。"""
    mock_get.side_effect = [
        _resp(200, youtube_api_v3_video_response),
        _resp(200, youtube_api_v3_channel_response),
    ]
    mock_ytt_class.return_value.list.return_value = [_track("ja", True, ROWS_EMPTY)]

    result = get_summary_data(VALID_URL)

    assert result.success is False
    assert result.error_code == ERROR_TRANSCRIPT_NOT_FOUND
    assert result.transcript is None


# =========================================================
# Step 5 / Y-36: 字幕の選択（言語非依存）
# =========================================================

def test_y36_manual_transcript_preferred_over_generated():
    """日本語が無いとき、手動作成字幕（ko）と自動生成字幕（es）なら、今と同じ順（先頭＝手動）が選ばれる。"""
    with patch("app.services.youtube.YouTubeTranscriptApi") as mock_ytt_class:
        mock_ytt_class.return_value.list.return_value = [
            _track("ko", False, ROWS_OK),
            _track("es", True, ROWS_OK),
        ]
        fetched = _fetch_any_available_transcript(VIDEO_ID, _Deadline(REQUEST_DEADLINE_SECONDS))

    assert fetched.language_code == "ko"
    assert fetched.is_generated is False


# =========================================================
# 設計書001 step 2: 日本語の字幕を優先する（ja 手動 → ja 自動 → 残りは今の順）
# =========================================================

def test_y36g_generated_japanese_preferred_over_manual_english():
    """手動の英語字幕と自動生成の日本語字幕がある → 日本語を選ぶ。"""
    with patch("app.services.youtube.YouTubeTranscriptApi") as mock_ytt_class:
        en = _track("en", False, ROWS_OK)
        ja = _track("ja", True, ROWS_OK)
        mock_ytt_class.return_value.list.return_value = [en, ja]
        fetched = _fetch_any_available_transcript(VIDEO_ID, _Deadline(REQUEST_DEADLINE_SECONDS))

    assert fetched.language_code == "ja"
    assert fetched.is_generated is True
    # 通信回数を増やさない：選んだ字幕だけを fetch する
    en.fetch.assert_not_called()
    ja.fetch.assert_called_once()


def test_y36h_manual_japanese_preferred_over_generated_japanese():
    """日本語の手動と自動がある → 手動を選ぶ（リストの順に関係なく）。"""
    with patch("app.services.youtube.YouTubeTranscriptApi") as mock_ytt_class:
        mock_ytt_class.return_value.list.return_value = [
            _track("en", False, ROWS_OK),
            _track("ja", True, ROWS_OK),
            _track("ja", False, ROWS_OK),
        ]
        fetched = _fetch_any_available_transcript(VIDEO_ID, _Deadline(REQUEST_DEADLINE_SECONDS))

    assert fetched.language_code == "ja"
    assert fetched.is_generated is False


def test_y36i_no_japanese_keeps_current_order():
    """日本語が無い → 今と同じ順（先頭）を選ぶ。"""
    with patch("app.services.youtube.YouTubeTranscriptApi") as mock_ytt_class:
        mock_ytt_class.return_value.list.return_value = [
            _track("en", False, ROWS_OK),
            _track("fr", True, ROWS_OK),
        ]
        fetched = _fetch_any_available_transcript(VIDEO_ID, _Deadline(REQUEST_DEADLINE_SECONDS))

    assert fetched.language_code == "en"


def test_y36j_empty_japanese_falls_back_to_next_candidate():
    """日本語が空 → 次の候補（残りの先頭）を選ぶ。"""
    with patch("app.services.youtube.YouTubeTranscriptApi") as mock_ytt_class:
        mock_ytt_class.return_value.list.return_value = [
            _track("en", False, ROWS_OK),
            _track("ja", True, ROWS_BLANK),
        ]
        fetched = _fetch_any_available_transcript(VIDEO_ID, _Deadline(REQUEST_DEADLINE_SECONDS))

    assert fetched.language_code == "en"


def test_y36b_generated_only_is_selected():
    """自動生成字幕（es）だけでも取得できる（言語で絞らない／US-4）。"""
    with patch("app.services.youtube.YouTubeTranscriptApi") as mock_ytt_class:
        mock_ytt_class.return_value.list.return_value = [_track("es", True, ROWS_OK)]
        fetched = _fetch_any_available_transcript(VIDEO_ID, _Deadline(REQUEST_DEADLINE_SECONDS))

    assert fetched.language_code == "es"


def test_y36c_empty_first_track_is_skipped():
    """先頭トラックが0行でも、次の中身のあるトラックを採用する。"""
    with patch("app.services.youtube.YouTubeTranscriptApi") as mock_ytt_class:
        mock_ytt_class.return_value.list.return_value = [
            _track("ja", False, ROWS_EMPTY),
            _track("en", True, ROWS_OK),
        ]
        fetched = _fetch_any_available_transcript(VIDEO_ID, _Deadline(REQUEST_DEADLINE_SECONDS))

    assert fetched.language_code == "en"


def test_y36d_blank_only_track_is_skipped():
    """全行が空白だけのトラックも「使えない」として飛ばす。"""
    with patch("app.services.youtube.YouTubeTranscriptApi") as mock_ytt_class:
        mock_ytt_class.return_value.list.return_value = [
            _track("ja", False, ROWS_BLANK),
            _track("en", True, ROWS_OK),
        ]
        fetched = _fetch_any_available_transcript(VIDEO_ID, _Deadline(REQUEST_DEADLINE_SECONDS))

    assert fetched.language_code == "en"


@pytest.mark.parametrize("tracks", [
    [],
    [_track("ja", False, ROWS_EMPTY), _track("en", True, ROWS_BLANK)],
])
def test_y36e_no_usable_track_returns_none(tracks):
    """リストが空／全トラックが空のときは None を返す。"""
    with patch("app.services.youtube.YouTubeTranscriptApi") as mock_ytt_class:
        mock_ytt_class.return_value.list.return_value = tracks
        fetched = _fetch_any_available_transcript(VIDEO_ID, _Deadline(REQUEST_DEADLINE_SECONDS))

    assert fetched is None


def test_y36f_transcripts_disabled_propagates():
    """TranscriptsDisabled はそのまま呼び出し元へ伝わる（握りつぶさない）。"""
    from youtube_transcript_api import TranscriptsDisabled

    with patch("app.services.youtube.YouTubeTranscriptApi") as mock_ytt_class:
        mock_ytt_class.return_value.list.side_effect = TranscriptsDisabled(VIDEO_ID)
        with pytest.raises(TranscriptsDisabled):
            _fetch_any_available_transcript(VIDEO_ID, _Deadline(REQUEST_DEADLINE_SECONDS))


# =========================================================
# Step 5 / Y-37: _TimeoutSession が締め切りから timeout を注入する
# =========================================================

def test_y37_timeout_session_injects_timeout():
    """呼び出し元が timeout を渡していても、締め切り由来の値で上書きする。"""
    session = _TimeoutSession(_Deadline(REQUEST_DEADLINE_SECONDS))

    with patch.object(requests.Session, "request") as mock_request:
        session.request("GET", "https://example.com/x", timeout=999)

    injected = mock_request.call_args.kwargs["timeout"]
    assert injected == (CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS)


def test_y37b_timeout_session_raises_when_deadline_expired():
    """期限切れなら super().request を呼ばずに requests.Timeout を投げる。"""
    deadline = _Deadline(REQUEST_DEADLINE_SECONDS)
    with patch.object(_Deadline, "remaining", return_value=-1.0):
        session = _TimeoutSession(deadline)
        with patch.object(requests.Session, "request") as mock_request:
            with pytest.raises(requests.exceptions.Timeout):
                session.request("GET", "https://example.com/x")

    mock_request.assert_not_called()


# =========================================================
# Step 6 / Y-38: 例外の投げ分け
# =========================================================

@pytest.mark.parametrize("injected_exception,expected_error_code", [
    (requests.exceptions.ConnectionError("dns failure"), ERROR_NETWORK_ERROR),
    (requests.exceptions.Timeout("read timed out"), ERROR_NETWORK_ERROR),
])
@patch("app.services.youtube.requests.get")
@patch("app.services.youtube.YouTubeTranscriptApi")
def test_y38_network_exception_becomes_network_error(
    mock_ytt_class, mock_get, injected_exception, expected_error_code,
    youtube_api_v3_video_response, youtube_api_v3_channel_response,
):
    """字幕取得の接続失敗・タイムアウトは NETWORK_ERROR になる。"""
    mock_get.side_effect = [
        _resp(200, youtube_api_v3_video_response),
        _resp(200, youtube_api_v3_channel_response),
    ]
    mock_ytt_class.return_value.list.side_effect = injected_exception

    result = get_summary_data(VALID_URL)

    assert result.success is False
    assert result.error_code == expected_error_code
    assert result.message == MSG_NETWORK_ERROR


@patch("app.services.youtube.requests.get")
@patch("app.services.youtube.YouTubeTranscriptApi")
def test_y38b_ip_blocked_becomes_rate_limited(
    mock_ytt_class, mock_get, youtube_api_v3_video_response, youtube_api_v3_channel_response
):
    """IpBlocked（RequestBlocked の子）は RATE_LIMITED（待てば直る制限）。"""
    from youtube_transcript_api import IpBlocked

    mock_get.side_effect = [
        _resp(200, youtube_api_v3_video_response),
        _resp(200, youtube_api_v3_channel_response),
    ]
    mock_ytt_class.return_value.list.side_effect = IpBlocked(VIDEO_ID)

    result = get_summary_data(VALID_URL)

    assert result.error_code == ERROR_RATE_LIMITED


@patch("app.services.youtube.requests.get")
@patch("app.services.youtube.YouTubeTranscriptApi")
def test_y38c_youtube_request_failed_becomes_internal_error(
    mock_ytt_class, mock_get, youtube_api_v3_video_response, youtube_api_v3_channel_response
):
    """YouTubeRequestFailed（YouTube側の500/4xx）は RATE_LIMITED にせず INTERNAL_ERROR。"""
    from youtube_transcript_api import YouTubeRequestFailed

    mock_get.side_effect = [
        _resp(200, youtube_api_v3_video_response),
        _resp(200, youtube_api_v3_channel_response),
    ]
    mock_ytt_class.return_value.list.side_effect = YouTubeRequestFailed(VIDEO_ID, MagicMock())

    result = get_summary_data(VALID_URL)

    assert result.error_code == ERROR_INTERNAL


# =========================================================
# Step 6 / Y-39: VIDEO_NOT_FOUND 上書きの削除
# =========================================================

@patch("app.services.youtube.time.sleep")
@patch("app.services.youtube.requests.get")
@patch("app.services.youtube.YouTubeTranscriptApi")
def test_y39_network_error_is_not_overwritten_by_video_not_found(
    mock_ytt_class, mock_get, mock_sleep
):
    """メタデータ全滅＋NETWORK_ERROR でも VIDEO_NOT_FOUND に上書きしない（問題4）。"""
    retry_resp = _resp(503, {})
    mock_get.side_effect = [retry_resp, retry_resp, requests.exceptions.Timeout("oembed")]
    mock_ytt_class.return_value.list.side_effect = requests.exceptions.ConnectionError("dns")

    result = get_summary_data(VALID_URL)

    assert result.success is False
    assert result.error_code == ERROR_NETWORK_ERROR
    assert result.error_code != ERROR_VIDEO_NOT_FOUND
    assert result.title is None


@patch("app.services.youtube.time.sleep")
@patch("app.services.youtube.requests.get")
@patch("app.services.youtube.YouTubeTranscriptApi")
def test_y39b_transcript_disabled_is_not_overwritten_by_video_not_found(
    mock_ytt_class, mock_get, mock_sleep
):
    """メタデータ全滅でも、字幕側が TRANSCRIPT_DISABLED を返せた＝動画は存在する。"""
    from youtube_transcript_api import TranscriptsDisabled

    retry_resp = _resp(503, {})
    mock_get.side_effect = [retry_resp, retry_resp, requests.exceptions.Timeout("oembed")]
    mock_ytt_class.return_value.list.side_effect = TranscriptsDisabled(VIDEO_ID)

    result = get_summary_data(VALID_URL)

    assert result.error_code == ERROR_TRANSCRIPT_DISABLED


# =========================================================
# Step 7 / Y-40: 締め切り _Deadline
# =========================================================

@patch("app.services.youtube.time.monotonic")
def test_y40_deadline_expiry(mock_monotonic):
    """生成直後は未期限、budget を超えて時間が進むと期限切れになる。"""
    mock_monotonic.return_value = 1000.0
    deadline = _Deadline(REQUEST_DEADLINE_SECONDS)

    assert deadline.expired() is False
    assert deadline.remaining() == pytest.approx(REQUEST_DEADLINE_SECONDS)

    mock_monotonic.return_value = 1000.0 + REQUEST_DEADLINE_SECONDS + 1
    assert deadline.expired() is True


@patch("app.services.youtube.time.monotonic")
def test_y40b_timeout_tuple_caps_by_remaining(mock_monotonic):
    """接続・読取の両方が残り時間以下になり、上限は定数で頭打ちになる。"""
    mock_monotonic.return_value = 1000.0

    # 残り100秒 → 定数で頭打ち
    long_deadline = _Deadline(100)
    assert long_deadline.timeout_tuple() == (CONNECT_TIMEOUT_SECONDS, READ_TIMEOUT_SECONDS)
    # oEmbed は読取上限が 5
    assert long_deadline.timeout_tuple(OEMBED_TIMEOUT_SECONDS) == (
        CONNECT_TIMEOUT_SECONDS,
        OEMBED_TIMEOUT_SECONDS,
    )

    # 残り3秒 → 接続も読取も 3
    assert _Deadline(3).timeout_tuple() == (3, 3)

    # 残り0.1秒 → 両方とも残り時間以下
    connect, read = _Deadline(0.1).timeout_tuple()
    assert connect == pytest.approx(0.1)
    assert read == pytest.approx(0.1)


@patch("app.services.youtube.time.monotonic")
def test_y40c_timeout_tuple_raises_when_expired(mock_monotonic):
    """期限切れなら値を返さず requests.Timeout を投げる（無制限待ちの事故を防ぐ）。"""
    mock_monotonic.return_value = 1000.0
    deadline = _Deadline(REQUEST_DEADLINE_SECONDS)

    mock_monotonic.return_value = 1000.0 + REQUEST_DEADLINE_SECONDS
    with pytest.raises(requests.exceptions.Timeout):
        deadline.timeout_tuple()


@patch("app.services.youtube.time.monotonic")
@patch("app.services.youtube.requests.get")
@patch("app.services.youtube.YouTubeTranscriptApi")
def test_y40d_expired_deadline_skips_transcript_fetch(mock_ytt_class, mock_get, mock_monotonic):
    """締め切り切れなら、字幕取得を呼ばずに NETWORK_ERROR を返す。"""
    call_count = {"n": 0}

    def fake_monotonic():
        # 1回目（_Deadline 生成時）以降は締め切りを大きく超えた時刻を返す
        call_count["n"] += 1
        return 1000.0 if call_count["n"] == 1 else 9999.0

    mock_monotonic.side_effect = fake_monotonic

    result = get_summary_data(VALID_URL)

    assert result.success is False
    assert result.error_code == ERROR_NETWORK_ERROR
    mock_ytt_class.assert_not_called()
    mock_get.assert_not_called()
