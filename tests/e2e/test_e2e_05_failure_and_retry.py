"""E2E-05：失敗と再挑戦（設計書001 変わること 5）。

実行環境：デプロイ後。字幕が無い動画と通常の動画を1本ずつ送る（要約は通常の1本だけ・約3.5円）。
  ai-vault run --why "YouTube Docs Workerの失敗と再挑戦をe2eで確かめる" \
    --env 'INTAKE_API_KEY=op://ai-vault/qr425gofym75gyljsptkupukzy/credential' \
    -- env E2E05_NO_CAPTION_VIDEO_ID=… E2E05_NORMAL_VIDEO_ID=… \
       .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_05_failure_and_retry.py -s
「要約だけの失敗は要約だけやり直す」「2回だめなら【要約失敗】」は step 6 の単体テストで確かめる。
"""

import json
import os
from datetime import datetime, timezone

import pytest

from tests.e2e._worker_helpers import (caption_call_times, document_id_from_url, google_documents, intake_key,
                                       post_jobs, save_state, wait_until_done, worker_db_rows)

pytestmark = pytest.mark.e2e


def _headings(doc: dict) -> list[str]:
    out = []
    for element in doc["body"]["content"]:
        paragraph = element.get("paragraph")
        if not paragraph or not paragraph.get("paragraphStyle", {}).get("namedStyleType", "").startswith("HEADING"):
            continue
        out.append("".join(e.get("textRun", {}).get("content", "") for e in paragraph["elements"]).strip())
    return out


def _log_time_utc(text: str) -> float:
    """worker のログの時刻（コンテナの UTC。例 2026-11-28 17:00:59,386）を、UNIX 時刻（秒）にする。"""
    return datetime.strptime(text, "%Y-%m-%d %H:%M:%S,%f").replace(tzinfo=timezone.utc).timestamp()


def verify_retry_order_and_failure_document(failed_id: str, normal_id: str) -> None:
    jobs = wait_until_done([failed_id, normal_id], timeout_seconds=1800)
    assert jobs[normal_id]["status"] == "completed"
    assert jobs[failed_id]["status"] == "failed"
    assert jobs[failed_id]["failures"]["caption"] == 2

    # 通常の1本が完了してから、字幕の無い1本の2回目を呼んだこと（待ちが0本になってから再挑戦）。
    # 完了の時刻（ストックの completed_at）と、字幕 API を呼んだ時刻（worker のログ）を、どちらも UTC の UNIX 時刻にそろえて直接比べる
    rows = dict((r[0], r[1:]) for r in worker_db_rows(
        f"SELECT job_id, completed_at, failure_history FROM jobs WHERE job_id IN ('{failed_id}', '{normal_id}')"))
    normal_completed_at = float(rows[normal_id][0])
    calls = caption_call_times([failed_id])[failed_id]
    assert len(calls) == 2, calls
    second_call_at = _log_time_utc(calls[1])
    # 時刻のそろえ方の確かめ：2回目の失敗の記録（ストックの ISO 時刻）は、2回目を呼んだあと数十秒以内
    second_failure_at = datetime.fromisoformat(json.loads(rows[failed_id][1])[-1]["at"]).timestamp()
    assert 0 <= second_failure_at - second_call_at < 120, (second_call_at, second_failure_at)
    print(f"\n[E2E-05] 通常の1本の完了 → 字幕の2回目：{second_call_at - normal_completed_at:.1f}秒後")
    assert normal_completed_at < second_call_at

    # 【文字起こし失敗】のドキュメントができ、要約・文字起こしが無い
    doc_id = document_id_from_url(jobs[failed_id]["document_url"])
    info = google_documents([doc_id])[doc_id]
    assert info["drive"]["name"].startswith("【文字起こし失敗】")
    headings = _headings(info["docs"])
    print(f"[E2E-05] 失敗ドキュメントの見出し: {headings}")
    assert headings[0].startswith("【文字起こし失敗】")
    assert "文字起こし" not in headings
    assert not any(h.startswith("付録") or h == "処理の記録" for h in headings)


def test_e2e_05_caption_failure_is_retried_last_then_failure_document():
    # 送り直さずに、前に送った2本を確かめ直すときは E2E05_JOB_IDS=字幕の無い1本,通常の1本 を渡す（お金がかからない）
    if os.getenv("E2E05_JOB_IDS"):
        failed_id, normal_id = os.environ["E2E05_JOB_IDS"].split(",")
        verify_retry_order_and_failure_document(failed_id, normal_id)
        return
    no_caption = os.environ["E2E05_NO_CAPTION_VIDEO_ID"]
    normal = os.environ["E2E05_NORMAL_VIDEO_ID"]
    response = post_jobs({"urls": [f"https://www.youtube.com/watch?v={no_caption}",
                                   f"https://www.youtube.com/watch?v={normal}"]}, intake_key())
    assert response.status_code == 202, response.text
    failed_id, normal_id = [j["job_id"] for j in response.json()["jobs"]]
    save_state("e2e05_job_ids", [failed_id, normal_id])
    verify_retry_order_and_failure_document(failed_id, normal_id)
