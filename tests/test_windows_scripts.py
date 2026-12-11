"""Windows で動かすスクリプトの、ファイルとしての決まり（設計書002）。手元だけで確かめられる。"""

import hashlib
import re
from pathlib import Path

import pytest

WINDOWS = Path(__file__).resolve().parents[1] / "scripts" / "windows"
SCRIPTS = ("Start-FailedContainers.ps1", "Install-ContainerRecovery.ps1")


@pytest.mark.parametrize("name", SCRIPTS)
def test_ps1_is_utf8_with_bom_and_crlf(name):
    """BOM が無いと、Windows PowerShell 5.1 が日本語を化けさせる。"""
    raw = (WINDOWS / name).read_bytes()
    assert raw[:3] == b"\xef\xbb\xbf"
    assert b"\n" not in raw.replace(b"\r\n", b"")
    raw.decode("utf-8-sig")


def test_install_command_block_has_the_hashes_of_the_current_scripts():
    """スクリプトを変えたら、命令のかたまり（と手順書のスライド）を作り直す。"""
    block = (WINDOWS / "install-command-block.txt").read_text(encoding="utf-8")
    written = dict(re.findall(r"^'([\w-]+\.ps1)' = '([0-9A-F]{64})'$", block, flags=re.M))
    actual = {name: hashlib.sha256((WINDOWS / name).read_bytes()).hexdigest().upper() for name in SCRIPTS}
    assert written == actual
