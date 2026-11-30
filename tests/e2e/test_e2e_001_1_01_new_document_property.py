"""E2E-01（設計書001-1 変わること 1）：worker がこれから作る文書に公開の札 video_id が付き、ユーザーの gws から札で見つかる。

実行環境：デプロイ後。1本を本番の worker に送って完了させる（本物の OpenAI を1回使う。約1.3〜2.3円）。
  ai-vault run --why "YouTube Docs Workerの公開の札をe2eで確かめる" \
    --env 'INTAKE_API_KEY=op://ai-vault/qr425gofym75gyljsptkupukzy/credential' \
    -- env E2E_001_1_VIDEO_ID=<動画ID> .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_001_1_01_new_document_property.py -s
見えない札（appProperties）は worker のアプリからしか見えないので、worker のコンテナの中から worker と同じ鍵で読む
（秘密はコンテナの外へ出さない）。公開の札の検索は、Mac のユーザーの gws（別の OAuth クライアント）で行う。
作った文書は、あとの E2E-02 でも使うので消さない（job_id は E2E_STATE_FILE に残す）。
"""

import json
import os
import re
import subprocess
import time

import pytest

from tests.e2e._worker_helpers import (_GOOGLE_PRELUDE, PROD_COMPOSE, exec_python, intake_key, post_jobs,
                                       save_state, wait_until_done, worker_db_rows)

pytestmark = pytest.mark.e2e

FOLDER_ID = "1YLBhK4IjfjxiNkC1lTuwufOV5xN7PjQt"
VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")
SEARCH_WAIT_SECONDS = 180  # 札を付けた直後から検索に当たるか（反映の遅れ）を測る上限


def gws_search_by_property(video_id: str) -> list[dict]:
    """ユーザーの gws で、保存先フォルダの中を公開の札で探す（フォルダ・種類・ゴミ箱除外で絞り、全ページをたどる。設計書001-1 §5-2（見直し前の参考手順）の 3・4 と、5 の札の条件）。

    最後のページまでたどり、incompleteSearch が true のページがあれば失敗にする。
    """
    assert VIDEO_ID_RE.fullmatch(video_id)
    params = {
        "q": (f"'{FOLDER_ID}' in parents and mimeType = 'application/vnd.google-apps.document' and trashed = false"
              f" and properties has {{ key='video_id' and value='{video_id}' }}"),
        "fields": "nextPageToken,incompleteSearch,files(id,name,createdTime)",
        "pageSize": 100,
    }
    result = subprocess.run(["gws", "drive", "files", "list", "--page-all", "--page-limit", "100",
                             "--params", json.dumps(params)], capture_output=True, text=True, timeout=120)
    assert result.returncode == 0, f"gws の検索に失敗しました（exit {result.returncode}）"
    pages = [json.loads(line) for line in result.stdout.splitlines() if line.strip().startswith("{")]
    assert pages, "gws の応答がありません"
    assert not any(p.get("incompleteSearch") for p in pages), "incompleteSearch が true（確認できなかった）"
    assert not pages[-1].get("nextPageToken"), "最後のページまでたどれていません"
    return [f for p in pages for f in p.get("files") or []]


def worker_tags(document_id: str) -> dict:
    """worker と同じ鍵で、名前・見えない札・公開の札を読む（コンテナの中で）。"""
    code = _GOOGLE_PRELUDE + (
        f"r = requests.get(s.google_drive_api_base_url + '/files/' + {document_id!r}, headers=H, timeout=30,\n"
        "    params={'fields': 'id,name,parents,appProperties,properties,trashed', 'supportsAllDrives': 'true'})\n"
        "print(json.dumps({'status': r.status_code, 'file': r.json()}, ensure_ascii=False))\n"
    )
    return json.loads(exec_python(PROD_COMPOSE, "worker", code))


def test_e2e_001_1_01_new_document_has_public_video_id():
    video_id = os.environ["E2E_001_1_VIDEO_ID"]
    assert VIDEO_ID_RE.fullmatch(video_id)
    response = post_jobs({"url": f"https://www.youtube.com/watch?v={video_id}"}, intake_key())
    assert response.status_code == 202, response.text
    job_id = response.json()["jobs"][0]["job_id"]
    save_state("e2e_001_1_01_job_id", job_id)

    job = wait_until_done([job_id], timeout_seconds=1800)[job_id]
    assert job["status"] == "completed", job

    # 文書 ID は worker の DB から取る
    rows = worker_db_rows(f"SELECT document_id, video_id FROM jobs WHERE job_id = '{job_id}'")
    assert len(rows) == 1 and rows[0][0] and rows[0][1] == video_id, rows
    document_id = rows[0][0]

    # 見えない札・公開の札・名前（worker の鍵で読む）
    info = worker_tags(document_id)
    assert info["status"] == 200, info["status"]
    file = info["file"]
    assert file["appProperties"] == {"video_id": video_id, "job_id": job_id}  # 変わらないこと 2
    assert file["properties"] == {"video_id": video_id}                       # 公開の札は動画 ID だけ
    assert FOLDER_ID in file["parents"] and file["trashed"] is False
    assert re.fullmatch(r".+ ｜ .+ ｜ \d{4}-\d{2}-\d{2}", file["name"]), "名前の形が違います"  # 変わらないこと 1

    # ユーザーの gws（別の OAuth クライアント）から公開の札で見つかる。当たるまでの秒数を測る
    started = time.monotonic()
    while True:
        found = gws_search_by_property(video_id)
        if document_id in [f["id"] for f in found]:
            break
        assert time.monotonic() - started < SEARCH_WAIT_SECONDS, "公開の札で見つかりません"
        time.sleep(10)
    waited = time.monotonic() - started
    print(f"\n[E2E-001-1-01] 札で見つかった数: {len(found)}、当たるまで約 {waited:.0f} 秒"
          f"、文書 {document_id[:4]}…（{len(document_id)}桁）")
