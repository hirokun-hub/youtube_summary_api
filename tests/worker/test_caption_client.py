"""CaptionClient（字幕 API を1回呼び、取れた／待て／失敗に分ける）。通信はモック。"""

from unittest.mock import MagicMock

import pytest
import requests

from docs_worker.caption_client import CaptionClient
from docs_worker.models import CaptionResult
from docs_worker.youtube_url import extract_video_id

VID = "dQw4w9WgXcQ"


def _client(status=200, payload=None, exc=None):
    session = MagicMock()
    if exc:
        session.post.side_effect = exc
    else:
        r = MagicMock()
        r.status_code = status
        r.json.return_value = payload
        session.post.return_value = r
    return CaptionClient("http://api:10000/api/v1/summary", "cap-KEY", session=session), session


def test_cc_mobile_url_is_sent_as_canonical_url_with_key():
    client, session = _client(payload={"success": True, "transcript": "[00:00:01] a", "title": "t"})
    video_id = extract_video_id(f"https://m.youtube.com/watch?v={VID}")
    result = client.fetch(video_id)
    assert result.kind == CaptionResult.OK
    assert session.post.call_args.kwargs["json"] == {"url": f"https://www.youtube.com/watch?v={VID}"}
    assert session.post.call_args.kwargs["headers"] == {"X-API-KEY": "cap-KEY"}


def test_cc_client_rate_limited_is_wait():
    client, _ = _client(payload={"success": False, "error_code": "CLIENT_RATE_LIMITED", "retry_after": 42})
    result = client.fetch(VID)
    assert result.kind == CaptionResult.WAIT and result.retry_after == 42


def test_cc_failure_keeps_metadata():
    client, _ = _client(payload={"success": False, "error_code": "TRANSCRIPT_DISABLED", "title": "動画", "tags": ["a"]})
    result = client.fetch(VID)
    assert result.kind == CaptionResult.FAILED and result.error_code == "TRANSCRIPT_DISABLED"
    assert result.payload == {"title": "動画", "tags": ["a"]}


@pytest.mark.parametrize("kwargs", [{"exc": requests.ConnectionError("x")}, {"status": 502}])
def test_cc_unreachable_is_transient(kwargs):
    client, _ = _client(**kwargs)
    assert client.fetch(VID).kind == CaptionResult.TRANSIENT


def test_cc_forbidden_is_failed():
    client, _ = _client(status=403, payload={})
    assert client.fetch(VID).kind == CaptionResult.FAILED
