"""E2E-04（設計書002 step 4）：SSH のバッチのファイルは、管理者だけが書き換えられる。

実行環境：デプロイ後（Windows の実機）。ユーザーが導入したあとに動かす。
本番のファイル・許可・持ち主は読むだけで、1つも変えない（書き込み用に開けてしまっても、何も書かずに閉じる）。
  E2E_SSH_SCRIPT_SHA256 … 導入の前に控えた Update-WslSshPortProxy.ps1 の SHA-256
  E2E_SSH_SCRIPT_SHA256=... .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_002_04_scripts_folder_acl.py -s
"""

import hashlib
import json
import os
from pathlib import Path

import pytest

from tests.e2e._windows_host import powershell

pytestmark = pytest.mark.e2e

SSH_SCRIPT = r"C:\Scripts\Update-WslSshPortProxy.ps1"
INSTALL_DIR = r"C:\Program Files\ContainerRecovery"
TASK = "Docker Failed Container Recovery"
TASK_ARGUMENTS = rf'-NoProfile -ExecutionPolicy Bypass -File "{INSTALL_DIR}\Start-FailedContainers.ps1"'
BATCH = Path(__file__).resolve().parents[2] / "scripts" / "windows" / "Start-FailedContainers.ps1"
ADMIN_SIDS = {
    "S-1-5-32-544",  # Administrators
    "S-1-5-18",  # SYSTEM
    "S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464",  # TrustedInstaller
}
CREATOR_OWNER = "S-1-3-0"  # これから作る人への許可の型で、今の誰かへの許可ではない
# 書き込み・追記・削除・許可の書き換え・持ち主の書き換え（汎用の書き込み・すべてを含む）
WRITE_RIGHTS = 0x500D0156

_READ_ACLS = rf"""
$paths = @('C:\Scripts') + @(Get-ChildItem -LiteralPath C:\Scripts -Force -Recurse | ForEach-Object {{ $_.FullName }})
$paths += '{INSTALL_DIR}', '{INSTALL_DIR}\Start-FailedContainers.ps1', '{INSTALL_DIR}\Install-ContainerRecovery.ps1'
$paths += @(Get-ChildItem -LiteralPath '{INSTALL_DIR}' -Force -Recurse | ForEach-Object {{ $_.FullName }})
$sidType = [Security.Principal.SecurityIdentifier]
$items = foreach ($path in $paths) {{
    $acl = Get-Acl -LiteralPath $path
    $rules = @($acl.GetAccessRules($true, $true, $sidType) | ForEach-Object {{
        @{{ sid = $_.IdentityReference.Value; allow = ($_.AccessControlType -eq 'Allow'); rights = [int]$_.FileSystemRights }}
    }})
    @{{ path = $path; owner = $acl.GetOwner($sidType).Value; rules = $rules }}
}}
ConvertTo-Json -InputObject @($items) -Depth 4 -Compress
"""

# 資格を求めて開くだけ。開けても、何も書かずにすぐ閉じる
_TRY_OPEN = rf"""
$principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
"admin=$($principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator))"
foreach ($right in 'WriteData', 'ChangePermissions', 'TakeOwnership') {{
    try {{
        $stream = New-Object IO.FileStream('{SSH_SCRIPT}', [IO.FileMode]::Open,
            [Security.AccessControl.FileSystemRights]$right, [IO.FileShare]::ReadWrite, 4096, [IO.FileOptions]::None)
        $stream.Close()
        "$right=opened"
    }} catch [UnauthorizedAccessException] {{
        "$right=denied"
    }}
}}
"""


def test_e2e_002_04_only_admins_can_write_the_folders_and_files():
    items = json.loads(powershell(_READ_ACLS))
    assert len(items) >= 5

    for item in items:
        assert item["owner"] in ADMIN_SIDS, f"持ち主が管理者側ではありません: {item['path']}"
        writable = [
            rule
            for rule in item["rules"]
            if rule["allow"] and rule["sid"] not in ADMIN_SIDS | {CREATOR_OWNER} and rule["rights"] & WRITE_RIGHTS
        ]
        # SID はユーザーのものが混じりうるので、件数だけを出す
        assert not writable, f"管理者でない相手が書き換えられます（{len(writable)}件）: {item['path']}"


def test_e2e_002_04_an_ordinary_program_cannot_open_the_ssh_script_for_changes():
    found = dict(line.split("=", 1) for line in powershell(_TRY_OPEN).split())
    assert found["admin"] == "False", "このテストは、管理者でない権限で動かします"
    for right in ("WriteData", "ChangePermissions", "TakeOwnership"):
        assert found[right] == "denied", f"{right} で開けてしまいました"


def test_e2e_002_04_ssh_script_content_is_unchanged():
    expected = os.environ.get("E2E_SSH_SCRIPT_SHA256", "")
    assert expected, "導入の前に控えた SHA-256 を E2E_SSH_SCRIPT_SHA256 で渡してください"
    actual = powershell(f"(Get-FileHash -LiteralPath '{SSH_SCRIPT}' -Algorithm SHA256).Hash").strip()
    assert actual.upper() == expected.upper()


def test_e2e_002_04_task_runs_the_installed_batch_without_admin_rights():
    task = json.loads(
        powershell(
            f"$task = Get-ScheduledTask -TaskName '{TASK}'\n"
            "$actions = @($task.Actions | ForEach-Object { @{ execute = $_.Execute; arguments = $_.Arguments } })\n"
            "ConvertTo-Json -Compress -Depth 4 -InputObject @{ actions = $actions; level = \"$($task.Principal.RunLevel)\" }"
        )
    )
    assert task["actions"] == [{"execute": "powershell.exe", "arguments": TASK_ARGUMENTS}]
    assert task["level"] == "Limited"


def test_e2e_002_04_installed_batch_is_the_one_in_the_repository():
    path = rf"{INSTALL_DIR}\Start-FailedContainers.ps1"
    installed = powershell(f"(Get-FileHash -LiteralPath '{path}' -Algorithm SHA256).Hash").strip()
    assert installed.upper() == hashlib.sha256(BATCH.read_bytes()).hexdigest().upper()
