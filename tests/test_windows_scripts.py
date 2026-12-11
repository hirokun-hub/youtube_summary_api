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
    written = dict(re.findall(r"^\$sha\['([\w-]+\.ps1)'\] =\n'([0-9A-F]{64})'$", block, flags=re.M))
    actual = {name: hashlib.sha256((WINDOWS / name).read_bytes()).hexdigest().upper() for name in SCRIPTS}
    assert written == actual


def test_install_command_block_lines_fit_on_a_slide():
    """手順書のスライドで折り返さない長さ（12pt の等幅で、1行 80 字まで）。折り返すと、写したときに改行が入って壊れる。"""
    block = (WINDOWS / "install-command-block.txt").read_text(encoding="utf-8")
    assert max(len(line) for line in block.splitlines()) <= 80
    assert "\t" not in block and not any(line != line.strip() for line in block.splitlines())
    assert "" not in block.splitlines(), "空の行があると、貼っている途中で PowerShell が動き出す"
