"""設計書001 step 3-1: 受付用の URL → 動画ID（§5-1）。"""

import pytest

from docs_worker.youtube_url import canonical_watch_url, extract_video_id

VID = "dQw4w9WgXcQ"


@pytest.mark.parametrize("url", [
    f"https://www.youtube.com/watch?v={VID}",
    f"https://youtube.com/watch?v={VID}&t=30s",
    f"http://www.youtube.com/watch?feature=share&v={VID}",
    f"https://m.youtube.com/watch?v={VID}",
    f"https://youtu.be/{VID}",
    f"https://youtu.be/{VID}?si=abcdef",
    f"https://www.youtube.com/shorts/{VID}",
    f"https://youtube.com/shorts/{VID}?feature=share",
    f"https://www.youtube.com/live/{VID}",
    f"https://m.youtube.com/shorts/{VID}",
    f"  https://www.youtube.com/watch?v={VID}  ",
])
def test_url_accepts_youtube_video_urls(url):
    assert extract_video_id(url) == VID


@pytest.mark.parametrize("url", [
    "",
    "not a url",
    f"https://evil.example.com/watch?v={VID}",
    f"https://www.youtube.com.evil.example/watch?v={VID}",
    f"https://notyoutube.com/watch?v={VID}",
    f"ftp://www.youtube.com/watch?v={VID}",
    f"javascript:alert(1)//www.youtube.com/watch?v={VID}",
    "https://www.youtube.com/watch?v=short",
    f"https://www.youtube.com/watch?v={VID}x",
    "https://www.youtube.com/channel/UCxxxxxxxxxxxxxxxxxxxxxx",
    "https://www.youtube.com/",
    f"https://youtu.be/{VID}/extra",
    f"https://user:pass@www.youtube.com/watch?v={VID}",
])
def test_url_rejects_non_video_urls(url):
    assert extract_video_id(url) is None


def test_url_rejects_non_string():
    assert extract_video_id(None) is None  # type: ignore[arg-type]
    assert extract_video_id(123) is None  # type: ignore[arg-type]


def test_url_mobile_url_becomes_canonical_watch_url():
    """m.youtube.com の形を受け付け、字幕 API へは標準の URL を渡す（字幕 API は m. から ID を取り出せないため）。"""
    video_id = extract_video_id(f"https://m.youtube.com/watch?v={VID}&feature=share")
    assert canonical_watch_url(video_id) == f"https://www.youtube.com/watch?v={VID}"


def test_url_canonical_rejects_invalid_id():
    with pytest.raises(ValueError):
        canonical_watch_url("bad/id")
