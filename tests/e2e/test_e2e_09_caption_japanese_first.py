"""E2E-09：字幕 API が日本語の字幕を優先する（設計書001 変わること 9）。

実行環境：デプロイ後（WSL2 の本番の api に反映してから、Tailscale の中の Mac で実行する）。
  ai-vault run --why "字幕APIの日本語優先をe2eで確かめる" \
    --env 'CAPTION_API_KEY=op://ai-vault/dx7p4ic2wiqy5zxndebyy2d3hq/credential' \
    -- env E2E09_JA_VIDEO_ID=… E2E09_NON_JA_VIDEO_ID=… E2E09_NON_JA_EXPECTED_LANG=… .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_09_caption_japanese_first.py
（1Password の参照は、項目名に「(」があると使えないため、項目「YouTube Summary API Key (endoke-pc)」の ID で書く）
動画 ID は YouTubeTranscriptApi().list() で探し、実測記録に残す。呼び出しの間は1分あける。
2026-11-29 の実測で使った値：E2E09_JA_VIDEO_ID=kh_PnQ5mY2Y（en-US 自動 → ja 自動の順）、
E2E09_NON_JA_VIDEO_ID=nPD8lT-K6-I（en 自動 → it 自動）、E2E09_NON_JA_EXPECTED_LANG=en
"""

import os
import time

import pytest
import requests

pytestmark = pytest.mark.e2e

API_URL = os.getenv("E2E09_API_URL", "http://100.115.195.61:10000/api/v1/summary")


def _summary(video_id: str) -> dict:
    key = os.environ["CAPTION_API_KEY"]
    response = requests.post(API_URL, json={"url": f"https://www.youtube.com/watch?v={video_id}"},
                             headers={"X-API-KEY": key}, timeout=(10, 90))
    assert response.status_code == 200
    return response.json()


def test_e2e_09_japanese_preferred_and_others_unchanged():
    ja_video = os.environ["E2E09_JA_VIDEO_ID"]            # 日本語と別の言語の字幕を両方持つ日本語の動画
    other_video = os.environ["E2E09_NON_JA_VIDEO_ID"]     # 日本語の字幕が無い動画
    expected_other = os.environ["E2E09_NON_JA_EXPECTED_LANG"]  # 変更前の版で返っていた言語

    body = _summary(ja_video)
    assert body["success"] is True
    assert body["transcript_language"] == "ja"

    time.sleep(61)  # 字幕 API は1分に1回
    other = _summary(other_video)
    assert other["success"] is True
    assert other["transcript_language"] == expected_other
