"""e2e から Windows の命令を呼ぶための小さな道具（設計書002）。

Mac から `ssh wsl-sh` ごしに Windows PowerShell 5.1 を動かし、出力の文字と終わりの番号を返す。
  E2E_REMOTE … ssh の宛先（既定 wsl-sh）
"""

import base64
import os
import subprocess
from typing import NamedTuple

REMOTE = os.getenv("E2E_REMOTE", "wsl-sh")
POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
_PROLOGUE = (
    "$ErrorActionPreference = 'Stop'\n"
    "$ProgressPreference = 'SilentlyContinue'\n"
    "[Console]::OutputEncoding = [Text.Encoding]::UTF8\n"
)


class Result(NamedTuple):
    code: int
    out: str
    err: str


def run_powershell(script: str, timeout: int = 120) -> Result:
    """PowerShell のスクリプトを Windows で動かす（引用符の崩れを避けるため、Base64 で渡す）。"""
    encoded = base64.b64encode((_PROLOGUE + script).encode("utf-16-le")).decode("ascii")
    # 現在地が WSL の中のままだと Windows のプログラムが警告を出すので、/mnt/c に移る
    command = f"cd /mnt/c && {POWERSHELL} -NoProfile -NonInteractive -ExecutionPolicy Bypass -EncodedCommand {encoded}"
    done = subprocess.run(["ssh", REMOTE, command], capture_output=True, timeout=timeout)
    return Result(done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace"))


def powershell(script: str, timeout: int = 120) -> str:
    """成功する前提の PowerShell を動かして、出力の文字を返す。"""
    result = run_powershell(script, timeout)
    assert result.code == 0, f"PowerShell が失敗しました（番号 {result.code}）\n{result.out[-2000:]}\n{result.err[-2000:]}"
    return result.out
