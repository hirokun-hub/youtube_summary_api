"""worker の e2e（E2E-01〜08）で共通に使う道具（設計書001 step 8）。

e2e は Mac（Tailscale の中）から動かす。WSL2 の Docker への操作は `ssh wsl-sh` を通す。
  E2E_REMOTE      … ssh の宛先（既定 wsl-sh）。空にすると手元のマシンで docker を動かす（スタブ試験の手元確認用）
  E2E_REPO_DIR    … 宛先でのリポジトリの場所（既定 ~/Development/youtube_summary_api）
  WORKER_BASE_URL … worker の入口（既定 https://endoke-pc.tailee48cd.ts.net:8445）
  INTAKE_API_KEY  … 受付の鍵（ai-vault run で渡す。値は画面に出さない）
"""

import json
import os
import shlex
import subprocess
import tempfile
import time

import requests

REMOTE = os.getenv("E2E_REMOTE", "wsl-sh")
REPO_DIR = os.getenv("E2E_REPO_DIR", "~/Development/youtube_summary_api")
WORKER_BASE_URL = os.getenv("WORKER_BASE_URL", "https://endoke-pc.tailee48cd.ts.net:8445").rstrip("/")
PROD_COMPOSE = "docker compose -f docker-compose.yml -f compose.worker.yml"
E2E_COMPOSE = "docker compose -p youtube-docs-worker-e2e -f compose.worker-e2e.yml"


def sh(command: str, input_text: str | None = None, timeout: int = 900, check: bool = True) -> str:
    """リポジトリの場所でシェルのコマンドを動かし、標準出力を返す（WSL2 なら ssh を通す）。"""
    if REMOTE:
        argv = ["ssh", REMOTE, f"cd {REPO_DIR} && {command}"]
    else:
        argv = ["sh", "-c", command]
    result = subprocess.run(argv, input=input_text, capture_output=True, text=True, timeout=timeout)
    if check and result.returncode != 0:
        raise AssertionError(f"コマンドが失敗しました（exit {result.returncode}）: {command}\n{result.stderr[-2000:]}")
    return result.stdout


def exec_python(compose: str, service: str, code: str, timeout: int = 120) -> str:
    """コンテナの中で Python のコードを動かす（コードは標準入力で渡す）。"""
    return sh(f"{compose} exec -T {service} python -", input_text=code, timeout=timeout)


def intake_key() -> str:
    key = os.environ.get("INTAKE_API_KEY", "")
    assert key, "INTAKE_API_KEY を ai-vault run で渡してください"
    return key


def post_jobs(body: dict, key: str | None = None, timeout: float = 30) -> requests.Response:
    headers = {"Content-Type": "application/json"}
    if key is not None:
        headers["X-API-KEY"] = key
    return requests.post(f"{WORKER_BASE_URL}/api/v1/jobs", data=json.dumps(body), headers=headers, timeout=timeout)


def get_jobs(job_ids: list[str], unavailable_grace_seconds: int = 120) -> dict:
    """状態 API を呼ぶ。worker の再起動の間（Tailscale serve が 502 を返す・つながらない）は、少し待って呼び直す。"""
    deadline = time.monotonic() + unavailable_grace_seconds
    while True:
        try:
            response = requests.get(f"{WORKER_BASE_URL}/api/v1/jobs", params={"ids": ",".join(job_ids)}, timeout=30)
            if response.status_code == 200:
                return response.json()
            last = f"HTTP {response.status_code}"
        except requests.RequestException as exc:
            last = type(exc).__name__
        assert time.monotonic() < deadline, f"状態 API が答えません: {last}"
        time.sleep(3)


def wait_until_done(job_ids: list[str], timeout_seconds: int = 1800, interval: int = 15) -> dict[str, dict]:
    """全部が完了か失敗で確定になるまで待つ。"""
    deadline = time.monotonic() + timeout_seconds
    while True:
        jobs = {j["job_id"]: j for j in get_jobs(job_ids)["jobs"]}
        if len(jobs) == len(job_ids) and all(j["status"] in ("completed", "failed") for j in jobs.values()):
            return jobs
        assert time.monotonic() < deadline, f"時間内に終わりませんでした: {[(i, j['status']) for i, j in jobs.items()]}"
        time.sleep(interval)


def worker_db_rows(sql: str) -> list[list]:
    """本番の worker の SQLite を、worker のコンテナの中から読み取り専用で読む。"""
    code = (
        "import json,sqlite3\n"
        "c=sqlite3.connect('file:/app/data/worker/worker.db?mode=ro',uri=True)\n"
        f"print(json.dumps([list(r) for r in c.execute({sql!r}).fetchall()],ensure_ascii=False,default=str))\n"
    )
    return json.loads(exec_python(PROD_COMPOSE, "worker", code))


def quote(value: str) -> str:
    return shlex.quote(value)


STATE_FILE = os.getenv("E2E_STATE_FILE", "/tmp/youtube_docs_worker_e2e_state.json")


def save_state(key: str, value) -> None:
    """e2e のあいだで受け渡す値（E2E-04 で作った job_id を E2E-07 で使う、など）を Mac の一時ファイルに残す。"""
    try:
        with open(STATE_FILE, encoding="utf-8") as f:
            state = json.load(f)
    except FileNotFoundError:
        state = {}
    state[key] = value
    write_private_json(STATE_FILE, state)


def write_private_json(path: str | os.PathLike, value) -> None:
    """持ち主だけが読める（0600）一時ファイルに書き切ってから置き換える。

    job_id などの内部の識別子が入るので、ほかのアカウントから読めないようにする（前からあるファイルの権限も直る）。
    書く途中で失敗しても、前からあるファイルの中身は残る（ほかの e2e の値を失わない）。
    """
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(os.path.abspath(path)), prefix=".e2e-state-", suffix=".tmp")
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(value, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
        raise


def load_state(key: str):
    with open(STATE_FILE, encoding="utf-8") as f:
        return json.load(f)[key]


_GOOGLE_PRELUDE = """
import json, sys
from docs_worker.settings import load_settings
from docs_worker.google_docs_publisher import GoogleDocsPublisher
s = load_settings(); k = s.secrets
pub = GoogleDocsPublisher(k.google_oauth_client_id, k.google_oauth_client_secret, k.google_refresh_token, s.drive_folder_id)
token = pub._token()
import requests
H = {'Authorization': 'Bearer ' + token}
"""


def google_documents(document_ids: list[str]) -> dict:
    """worker と同じ OAuth クライアントとリフレッシュトークンで、Drive の情報と Docs の中身を読む。

    appProperties は作ったアプリからしか見えないため、ユーザーの gws ではなく worker の中から呼ぶ。
    秘密の値は worker のコンテナの外へ出さない（返すのは文書の情報だけ）。
    """
    code = _GOOGLE_PRELUDE + (
        f"ids = {document_ids!r}\n"
        "out = {}\n"
        "for i in ids:\n"
        "    d = requests.get(s.google_drive_api_base_url + '/files/' + i, headers=H, timeout=30,\n"
        "                     params={'fields': 'id,name,parents,appProperties,trashed,mimeType', 'supportsAllDrives': 'true'})\n"
        "    c = requests.get(s.google_docs_api_base_url + '/documents/' + i, headers=H, timeout=60)\n"
        "    out[i] = {'drive_status': d.status_code, 'drive': d.json(), 'docs_status': c.status_code, 'docs': c.json()}\n"
        "print(json.dumps(out, ensure_ascii=False))\n"
    )
    return json.loads(exec_python(PROD_COMPOSE, "worker", code, timeout=300))


def trash_documents(document_ids: list[str]) -> dict:
    """試験で作ったドキュメントをゴミ箱へ移す（消さない）。ユーザーの確認のあとにだけ使う。"""
    code = _GOOGLE_PRELUDE + (
        f"ids = {document_ids!r}\n"
        "print(json.dumps({i: requests.patch(s.google_drive_api_base_url + '/files/' + i, headers=H, timeout=30,\n"
        "    params={'supportsAllDrives': 'true'}, json={'trashed': True}).status_code for i in ids}))\n"
    )
    return json.loads(exec_python(PROD_COMPOSE, "worker", code, timeout=300))


def document_id_from_url(url: str) -> str:
    return url.split("/document/d/", 1)[1].split("/", 1)[0]


def caption_call_times(job_ids: list[str], since: str = "6h") -> dict[str, list[str]]:
    """worker のログの「字幕 API を呼びます」から、1本ごとの呼んだ時刻を集める（時刻は worker の UTC）。"""
    logs = sh(f"{PROD_COMPOSE} logs --no-color --no-log-prefix --since {since} worker")
    times: dict[str, list[str]] = {j: [] for j in job_ids}
    for line in logs.splitlines():
        if "字幕 API を呼びます" not in line:
            continue
        for job_id in job_ids:
            if f"job_id={job_id}" in line:
                times[job_id].append(line[1:24])  # 先頭の [YYYY-MM-DD HH:MM:SS,mmm]
    return times
