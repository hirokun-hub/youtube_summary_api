"""E2E-01：iPhone 相当の1本送り（設計書001 変わること 1）。

実行環境：デプロイ後。Mac（Tailscale の中）から、ショートカットと同じ形で送る。送った1本は本物の OpenAI で要約される（約3.5円）。
  ai-vault run --why "YouTube Docs Workerの受付をe2eで確かめる" \
    --env 'INTAKE_API_KEY=op://ai-vault/qr425gofym75gyljsptkupukzy/credential' \
    -- env E2E01_VIDEO_ID=… .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_01_intake_single.py -s
"""

import os
import re
import time

import pytest

from tests.e2e._worker_helpers import intake_key, post_jobs, save_state

pytestmark = pytest.mark.e2e


def test_e2e_01_single_url_like_shortcut():
    video_id = os.environ["E2E01_VIDEO_ID"]
    started = time.monotonic()
    response = post_jobs({"url": f"https://www.youtube.com/watch?v={video_id}"}, intake_key())
    elapsed = time.monotonic() - started
    assert response.status_code == 202, response.text
    body = response.json()
    assert re.fullmatch(r"受け付けました（待ち \d+本）", body["message"]), body["message"]
    assert re.fullmatch(r"[0-9a-f-]{36}", body["jobs"][0]["job_id"])
    assert elapsed < 5, f"応答が遅すぎます: {elapsed:.2f}秒"
    print(f"\n[E2E-01] 応答 {elapsed:.3f}秒・message={body['message']}")
    save_state("e2e01_job_ids", [body["jobs"][0]["job_id"]])
