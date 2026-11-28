"""E2E-03：鍵と届く範囲（設計書001 変わること 3）。

実行環境：デプロイ後。Mac（Tailscale の中）から。お金はかからない。
  ai-vault run --why "YouTube Docs Workerの鍵と届く範囲をe2eで確かめる" \
    --env 'INTAKE_API_KEY=op://ai-vault/qr425gofym75gyljsptkupukzy/credential' \
    -- .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_03_security.py -s
「Tailscale につながっていない端末から届かないこと」は、ユーザーの協力が要るので、手で確かめて実測記録に残す。
"""

import json
import os
import re
import socket

import pytest
import requests

from tests.e2e._worker_helpers import PROD_COMPOSE, WORKER_BASE_URL, intake_key, post_jobs, sh, worker_db_rows

pytestmark = pytest.mark.e2e

TAILSCALE_IP = os.getenv("E2E_TAILSCALE_IP", "100.115.195.61")
SECRET_NAMES = ("INTAKE_API_KEY", "CAPTION_API_KEY", "OPENAI_API_KEY", "GOOGLE_OAUTH_CLIENT_ID",
                "GOOGLE_OAUTH_CLIENT_SECRET", "GOOGLE_REFRESH_TOKEN", "API_KEY", "REFRESH_TOKEN")


def _reachable(host: str, port: int) -> bool:
    try:
        with socket.create_connection((host, port), timeout=5):
            return True
    except OSError:
        return False


def _job_count() -> int:
    return worker_db_rows("SELECT COUNT(*) FROM jobs")[0][0]


def test_e2e_03_keyless_and_wrong_key_are_rejected():
    before = _job_count()
    body = {"url": "https://www.youtube.com/watch?v=dQw4w9WgXcQ"}
    assert post_jobs(body, None).status_code == 401
    assert post_jobs(body, "wrong-key-" + "x" * 30).status_code == 401
    assert post_jobs(body, intake_key()[:-1]).status_code == 401
    assert _job_count() == before


def test_e2e_03_only_reachable_through_tailscale_serve():
    assert requests.get(f"{WORKER_BASE_URL}/healthz", timeout=15).status_code == 200
    assert not _reachable(TAILSCALE_IP, 18080), "Tailscale の住所の 18080 に直接届いてしまいます"

    # Windows の LAN の住所（形だけを記録する）
    # 日本語の Windows の ipconfig は CP932 で出るので、UTF-8 に直して読む
    ipconfig = sh("/mnt/c/Windows/System32/ipconfig.exe | iconv -f CP932 -t UTF-8")
    lan = [ip for ip in re.findall(r"IPv4[^:]*:\s*([0-9.]+)", ipconfig)
           if not ip.startswith(("100.", "127.", "172.")) and not ip.startswith("169.254.")]
    assert lan, "Windows の LAN の住所が見つかりません（確かめが抜けないよう、見つからなければ失敗にする）"
    shapes = [re.sub(r"\.\d+\.\d+$", ".x.x", ip) for ip in lan]
    print(f"\n[E2E-03] Windows の LAN の住所の形: {shapes}")
    for ip in lan:
        # 対照：同じ住所の api（0.0.0.0:10000 で公開）には届く＝この Mac から LAN の住所へ届く状態で確かめている
        assert _reachable(ip, 10000), "LAN の住所に届かない状態なので、18080 の確かめになりません"
        assert not _reachable(ip, 18080), "LAN の住所の 18080 に届いてしまいます"
    # 対照：Tailscale の住所の api（10000）には届く
    assert _reachable(TAILSCALE_IP, 10000)

    engine = sh("docker version --format '{{.Server.Version}}'").strip()
    print(f"[E2E-03] Docker Engine: {engine}")


def test_e2e_03_status_page_headers():
    response = requests.get(f"{WORKER_BASE_URL}/", timeout=15)
    assert response.status_code == 200
    assert response.headers["Content-Security-Policy"] == (
        "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
    assert response.headers["X-Content-Type-Options"] == "nosniff"
    assert response.headers["Referrer-Policy"] == "no-referrer"


def test_e2e_03_no_secrets_in_container_env():
    container = sh(f"{PROD_COMPOSE} ps -q worker").strip()
    env = json.loads(sh(f"docker inspect -f '{{{{json .Config.Env}}}}' {container}"))
    names = [item.split("=", 1)[0] for item in env]  # 名前だけを見る（値は出さない）
    print(f"\n[E2E-03] worker の環境変数の名前: {names}")
    assert not [n for n in names if n.upper() in SECRET_NAMES or "SECRET" in n.upper() or "TOKEN" in n.upper()]
