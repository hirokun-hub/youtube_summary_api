"""E2E-06：再起動と残高切れ（設計書001 変わること 6）。

実行環境：デプロイ後。実行場所は Mac（Tailscale の中）。WSL2 の Docker は ssh wsl-sh で操作する。

1. 残高切れ（本番から切り離した専用環境・スタブだけ・本物の外部サービスにつながない。お金はかからない）
     .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_06_restart_and_pause.py -k exhausted
   手元（Mac の Docker）で試すときは E2E_REMOTE= を付ける。

2. 再起動（本番の worker・本物の OpenAI を3回使う。約10円）
     ai-vault run --why "YouTube Docs Workerの再起動をe2eで確かめる" \
       --env 'INTAKE_API_KEY=op://ai-vault/qr425gofym75gyljsptkupukzy/credential' \
       -- env E2E06_VIDEO_IDS=id1,id2,id3 .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_06_restart_and_pause.py -k restart
"""

import json
import os
import time

import pytest

from tests.e2e._worker_helpers import (E2E_COMPOSE, PROD_COMPOSE, REMOTE, exec_python, get_jobs, intake_key,
                                       post_jobs, sh, wait_until_done)

pytestmark = pytest.mark.e2e

EXHAUSTED_CODES = ["credit_balance_exhausted", "organization_spend_limit_exceeded",
                   "project_spend_limit_exceeded", "organization_usage_limit_exceeded"]
E2E_VIDEO_ID = "e2e06stub01"  # スタブの試験用（11文字。本物の動画ではない）

# 専用環境の worker の中から、自分の入口と状態ページを調べる
_WORKER_CALL = """
import json, sys, urllib.request
key = open('/run/secrets/intake_api_key').read().strip()
def call(method, path, body=None):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request('http://127.0.0.1:8080' + path, data=data, method=method,
                                 headers={'Content-Type': 'application/json', 'X-API-KEY': key})
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, r.read().decode()
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode()
"""


def _worker(code: str) -> dict:
    return json.loads(exec_python(E2E_COMPOSE, "worker", _WORKER_CALL + code))


def _stub(path: str, body: dict | None = None) -> dict:
    code = (
        "import json, urllib.request\n"
        f"body = {json.dumps(body)!r}\n"
        f"req = urllib.request.Request('http://127.0.0.1:9000{path}', "
        "data=None if body == 'null' else body.encode(), method='GET' if body == 'null' else 'POST')\n"
        "print(urllib.request.urlopen(req, timeout=10).read().decode())\n"
    )
    return json.loads(exec_python(E2E_COMPOSE, "stub", code))


def _job_and_page(job_id: str) -> dict:
    return _worker(
        f"s, jobs = call('GET', '/api/v1/jobs?ids={job_id}')\n"
        "p, page = call('GET', '/')\n"
        "print(json.dumps({'job': json.loads(jobs)['jobs'][0], 'page': page}))\n"
    )


def _prod_snapshot() -> dict:
    """本番の worker の状態（コンテナの起動時刻と、ストックの件数・最後の更新）。"""
    started = sh(f"{PROD_COMPOSE} ps -q worker | xargs -r docker inspect -f '{{{{.State.StartedAt}}}}'").strip()
    code = (
        "import json,sqlite3\n"
        "c=sqlite3.connect('file:/app/data/worker/worker.db?mode=ro',uri=True)\n"
        "print(json.dumps(list(c.execute('SELECT COUNT(*), COALESCE(MAX(updated_at),0) FROM jobs').fetchone())))\n"
    )
    rows = json.loads(exec_python(PROD_COMPOSE, "worker", code)) if started else None
    return {"started": started, "jobs": rows}


def test_e2e_06_exhausted_pauses_and_resumes_in_isolated_env():
    # 本番の worker の状態を先に記録する（試験の後に変わっていないことを確かめる）。手元の試しでは本番が無い
    before = _prod_snapshot() if REMOTE else None

    # 起動とまったく同じ -p と -f で、出てくるものを確かめる
    services = sh(f"{E2E_COMPOSE} config --services").split()
    assert sorted(services) == ["stub", "worker"]
    config = sh(f"{E2E_COMPOSE} config --format json")
    for forbidden in (".config/youtube-docs-worker", "api:10000", "api.openai.com",
                      "googleapis.com", "18080", "8445"):
        assert forbidden not in config, f"専用環境の設定に本番のものが入っています: {forbidden}"
    parsed = json.loads(config)
    assert parsed["networks"]["e2e"].get("internal") is True
    assert not parsed["services"]["worker"].get("ports")
    # 本番の DB（./data/worker の bind mount）を使わず、使い捨ての volume だけを使う
    assert [v["type"] for v in parsed["services"]["worker"]["volumes"]] == ["volume"]

    sh(f"{E2E_COMPOSE} up -d --build", timeout=900)
    try:
        # worker が答えるまで待つ
        for _ in range(30):
            try:
                if _worker("s, b = call('GET', '/healthz')\nprint(json.dumps({'s': s}))\n")["s"] == 200:
                    break
            except AssertionError:
                pass
            time.sleep(2)

        assert _stub("/control/mode", {"openai": "exhausted"})["openai_mode"] == "exhausted"
        posted = _worker(f"s, b = call('POST', '/api/v1/jobs', {{'url': 'https://www.youtube.com/watch?v={E2E_VIDEO_ID}'}})\n"
                         "print(json.dumps({'s': s, 'b': json.loads(b)}))\n")
        assert posted["s"] == 202
        job_id = posted["b"]["jobs"][0]["job_id"]

        # 4つの公式コードを順に返させ、どのコードでも一時停止のまま・失敗に数えないことを確かめる
        deadline = time.monotonic() + 180
        while len(_stub("/control/state")["exhausted_codes_sent"]) < len(EXHAUSTED_CODES):
            assert time.monotonic() < deadline, "残高切れの確かめが進みません"
            time.sleep(3)
        state = _stub("/control/state")
        assert state["exhausted_codes_sent"][:4] == EXHAUSTED_CODES
        seen = _job_and_page(job_id)
        assert seen["job"]["status"] == "queued"
        assert seen["job"]["failures"] == {"caption": 0, "summary": 0, "write": 0}
        assert "● 一時停止中" in seen["page"] and "OpenAI の残高・利用上限切れ" in seen["page"]
        assert '<span class="label">待ち</span><span class="val">1本' in seen["page"]
        assert state["caption_calls"] == 1  # 字幕は保存済みなので、確かめのたびに字幕 API を呼ばない

        # 成功を返すように切り替え、短い確かめの間隔で自動再開し、完了まで進むことを確かめる
        _stub("/control/mode", {"openai": "ok"})
        deadline = time.monotonic() + 120
        while True:
            seen = _job_and_page(job_id)
            if seen["job"]["status"] == "completed":
                break
            assert time.monotonic() < deadline, f"再開して完了しませんでした: {seen['job']}"
            time.sleep(3)
        assert seen["job"]["failures"] == {"caption": 0, "summary": 0, "write": 0}
        assert seen["job"]["document_url"].startswith("https://docs.google.com/document/d/stubdoc")
        assert '<span class="pill ok">● 動作中</span>' in seen["page"]
        created = _stub("/control/state")["created"]
        assert [c["job_id"] for c in created.values()] == [job_id]  # ドキュメントは1つだけ
    finally:
        sh(f"{E2E_COMPOSE} down -v", timeout=300)

    # 専用環境が残っていないこと、本番の worker の状態と DB が試験の前と変わっていないこと
    assert sh("docker ps -a --filter label=com.docker.compose.project=youtube-docs-worker-e2e -q").strip() == ""
    assert sh("docker volume ls -q --filter label=com.docker.compose.project=youtube-docs-worker-e2e").strip() == ""
    if REMOTE:
        assert _prod_snapshot() == before


def test_e2e_06_restart_keeps_jobs_without_duplicates():
    """本番の worker：3本を送り、1本目の処理中に worker を再起動する。本物の OpenAI を使う（約10円）。"""
    video_ids = [v for v in os.environ["E2E06_VIDEO_IDS"].split(",") if v]
    assert len(video_ids) == 3
    response = post_jobs({"urls": [f"https://www.youtube.com/watch?v={v}" for v in video_ids]}, intake_key())
    assert response.status_code == 202, response.text
    job_ids = [j["job_id"] for j in response.json()["jobs"]]

    # 1本目が処理中になったら再起動する
    deadline = time.monotonic() + 300
    while get_jobs(job_ids[:1])["jobs"][0]["status"] != "processing":
        assert time.monotonic() < deadline, "1本目が処理中になりません"
        time.sleep(2)
    sh(f"{PROD_COMPOSE} restart worker", timeout=300)

    jobs = wait_until_done(job_ids, timeout_seconds=1800)
    for job in jobs.values():
        assert job["status"] == "completed", job
        assert job["failures"] == {"caption": 0, "summary": 0, "write": 0}, job

    # 同じ1本のドキュメントが2つできていない（find_document_by_job_id と同じ条件で1件だけ）
    code = (
        "import json\n"
        "from docs_worker.settings import load_settings\n"
        "from docs_worker.google_docs_publisher import GoogleDocsPublisher\n"
        "s = load_settings(); k = s.secrets\n"
        "pub = GoogleDocsPublisher(k.google_oauth_client_id, k.google_oauth_client_secret, k.google_refresh_token,\n"
        "                          s.drive_folder_id)\n"
        f"ids = {job_ids!r}\n"
        "r = {i: pub.find_document_by_job_id(i) for i in ids}\n"
        "print(json.dumps({i: [x.kind, [f.id for f in x.files]] for i, x in r.items()}))\n"
    )
    found = json.loads(exec_python(PROD_COMPOSE, "worker", code))
    for job_id in job_ids:
        kind, ids = found[job_id]
        assert kind == "found" and len(ids) == 1, (job_id, found[job_id])
