"""E2E-01（設計書002 step 5）：ログオンすると Docker Desktop が自動で起動する。

実行環境：デプロイ後（Windows の実機）。ユーザーが PC を再起動してログオンしたあとに動かす。読むだけ。
ログオンのきっかけは、本当のログオンでしか起きないため。
アイコンを押したかどうかは機械では分からないので、ユーザーに聞いて実測記録に書く。
  .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_002_01_docker_autostart.py -s
"""

import pytest

from tests.e2e._windows_host import powershell

pytestmark = pytest.mark.e2e

_READ = r"""
$settings = Get-Content -Raw -LiteralPath "$env:APPDATA\Docker\settings-store.json" | ConvertFrom-Json
"autostart=$($settings.AutoStart)"
$logon = Get-CimInstance Win32_LogonSession | Where-Object { $_.LogonType -in 2, 10, 11 } |
    Sort-Object StartTime -Descending | Select-Object -First 1
"logon=$($logon.StartTime.ToString('s'))"
$docker = Get-Process -Name 'Docker Desktop' | Sort-Object StartTime | Select-Object -First 1
"docker=$($docker.StartTime.ToString('s'))"
"""


def test_e2e_002_01_docker_desktop_starts_at_logon():
    found = dict(line.split("=", 1) for line in powershell(_READ).split() if "=" in line)
    print(f"\n[E2E-01 実測] ログオン {found.get('logon')}・Docker Desktop の開始 {found.get('docker')}")

    assert found["autostart"] == "True", "Docker Desktop の「サインイン時に起動」がオンではありません"
    # 同じ形（yyyy-MM-ddTHH:mm:ss）なので、文字のまま前後を比べられる
    assert found["docker"] >= found["logon"], "Docker Desktop の開始が、最後のログオンより前です"
