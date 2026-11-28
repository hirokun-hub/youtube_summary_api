"""E2E-04：1分に1本の自動処理（設計書001 変わること 4）。

実行環境：デプロイ後。2本を送り、1本目の処理中に3本目を足す。本物の OpenAI を3回使う（約10円）。
  ai-vault run --why "YouTube Docs Workerの1分1本の処理をe2eで確かめる" \
    --env 'INTAKE_API_KEY=op://ai-vault/qr425gofym75gyljsptkupukzy/credential' \
    -- env E2E04_VIDEO_IDS=id1,id2,id3 .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_04_paced_processing.py -s
ここで作ったドキュメントは E2E-07 で使うので消さない（job_id は E2E_STATE_FILE に残す）。
"""

import os
import time
from datetime import datetime

import pytest

from tests.e2e._worker_helpers import (caption_call_times, document_id_from_url, get_jobs, google_documents,
                                       intake_key, post_jobs, save_state, wait_until_done)

pytestmark = pytest.mark.e2e

FOLDER_ID = "1YLBhK4IjfjxiNkC1lTuwufOV5xN7PjQt"


def test_e2e_04_one_per_minute_and_added_while_processing():
    v1, v2, v3 = os.environ["E2E04_VIDEO_IDS"].split(",")
    response = post_jobs({"urls": [f"https://www.youtube.com/watch?v={v1}", f"https://www.youtube.com/watch?v={v2}"]},
                         intake_key())
    assert response.status_code == 202, response.text
    job_ids = [j["job_id"] for j in response.json()["jobs"]]

    deadline = time.monotonic() + 300
    while get_jobs(job_ids[:1])["jobs"][0]["status"] != "processing":
        assert time.monotonic() < deadline, "1本目が処理中になりません"
        time.sleep(2)
    third = post_jobs({"url": f"https://www.youtube.com/watch?v={v3}"}, intake_key())
    assert third.status_code == 202, third.text
    job_ids.append(third.json()["jobs"][0]["job_id"])
    save_state("e2e04_job_ids", job_ids)

    jobs = wait_until_done(job_ids, timeout_seconds=1800)
    for job_id in job_ids:
        assert jobs[job_id]["status"] == "completed", jobs[job_id]
        assert jobs[job_id]["document_url"]

    # 字幕 API を呼んだ時刻の間が、それぞれ60秒以上
    times = caption_call_times(job_ids)
    calls = sorted(datetime.strptime(t, "%Y-%m-%d %H:%M:%S,%f") for ts in times.values() for t in ts)
    assert all(times[j] for j in job_ids), times
    gaps = [(b - a).total_seconds() for a, b in zip(calls, calls[1:])]
    print(f"\n[E2E-04] 字幕 API の呼び出しの間（秒）: {[round(g, 1) for g in gaps]}")
    assert all(g >= 60 for g in gaps), gaps

    # 作られたドキュメントが保存先フォルダにある
    doc_ids = [document_id_from_url(jobs[j]["document_url"]) for j in job_ids]
    docs = google_documents(doc_ids)
    for doc_id in doc_ids:
        info = docs[doc_id]
        assert info["drive_status"] == 200
        assert FOLDER_ID in info["drive"]["parents"]
        assert info["drive"]["trashed"] is False
