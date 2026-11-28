"""E2E-02：AI のまとめ送り（設計書001 変わること 2）。

実行環境：デプロイ後。同じ動画を2回含む3本＋YouTube でない URL 1本を送る（受け付けた2本は本物の OpenAI で要約される・約7円）。
  ai-vault run --why "YouTube Docs Workerのまとめ送りをe2eで確かめる" \
    --env 'INTAKE_API_KEY=op://ai-vault/qr425gofym75gyljsptkupukzy/credential' \
    -- env E2E02_VIDEO_IDS=id1,id2 .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_02_intake_batch.py -s
"""

import os

import pytest

from tests.e2e._worker_helpers import get_jobs, intake_key, post_jobs, save_state

pytestmark = pytest.mark.e2e


def test_e2e_02_batch_merges_duplicates_and_rejects_non_youtube():
    first, second = os.environ["E2E02_VIDEO_IDS"].split(",")
    urls = [
        f"https://www.youtube.com/watch?v={first}",
        f"https://youtu.be/{first}",                  # 同じ動画（形だけ違う）
        f"https://www.youtube.com/watch?v={second}",
        "https://example.com/watch?v=dQw4w9WgXcQ",    # YouTube でない
    ]
    response = post_jobs({"urls": urls}, intake_key())
    assert response.status_code == 202, response.text
    body = response.json()
    assert body["accepted_count"] == 2
    assert body["merged_count"] == 1
    assert body["message"].startswith("受付 2本・重複で省略 1本")
    assert body["rejected"] == [{"url": urls[3], "reason": "YouTube の動画 URL ではありません"}]

    job_ids = list(dict.fromkeys(j["job_id"] for j in body["jobs"]))
    assert len(job_ids) == 2  # まとめた1本は、既存の1本と同じ job_id
    found = get_jobs(job_ids)
    assert sorted(j["job_id"] for j in found["jobs"]) == sorted(job_ids)
    assert found["not_found"] == []
    print(f"\n[E2E-02] message={body['message']}")
    save_state("e2e02_job_ids", job_ids)
