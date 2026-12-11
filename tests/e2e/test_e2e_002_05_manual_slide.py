"""E2E-05（設計書002 step 3）：手順書がドライブにある。

実行環境：デプロイ後（Google ドライブ）。上げた先のファイルは、ドライブにしか無いため。
gws（hiroaki.e@hero-arc.com のアカウント）でドライブから取り出し、pdfinfo・pdftotext（poppler）で読む。読むだけ。
  .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_002_05_manual_slide.py -s
"""

import hashlib
import json
import re
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.e2e

NAME = "002_再起動後の入れ物の自動復帰_手順書.pdf"
WINDOWS = Path(__file__).resolve().parents[2] / "scripts" / "windows"
CODE_PAGES = (2, 3, 4)  # 1ページ目は手順、2〜4ページ目に命令を分けて載せる（ユーザーの決定。2026-12-11）
# 命令の枠のある場所（pt）。ページの上の2段と、下の注記を含めない
CODE_BOX = {"-x": "40", "-y": "80", "-W": "640", "-H": "300"}


def gws(*args: str) -> str:
    return subprocess.run(["gws", "drive", *args], capture_output=True, text=True, check=True).stdout


@pytest.fixture(scope="module")
def pdf(tmp_path_factory) -> Path:
    query = {"q": f"name = '{NAME}' and trashed = false", "fields": "files(id,name)"}
    found = json.loads(gws("files", "list", "--params", json.dumps(query)))["files"]
    assert len(found) == 1, f"ドライブに「{NAME}」が {len(found)} 個あります"
    path = tmp_path_factory.mktemp("manual") / NAME
    gws("files", "get", "--params", json.dumps({"fileId": found[0]["id"], "alt": "media"}), "--output", str(path))
    return path


def test_e2e_002_05_manual_is_16_by_9(pdf):
    info = subprocess.run(["pdfinfo", str(pdf)], capture_output=True, text=True, check=True).stdout
    pages = int(re.search(r"^Pages:\s+(\d+)", info, flags=re.M).group(1))
    width, height = map(float, re.search(r"^Page size:\s+([\d.]+) x ([\d.]+)", info, flags=re.M).groups())
    assert pages == 1 + len(CODE_PAGES)
    assert abs(width / height - 16 / 9) < 0.01


def test_e2e_002_05_command_block_in_the_pdf_is_exactly_the_original(pdf):
    lines: list[str] = []
    for page in CODE_PAGES:
        crop = [arg for pair in CODE_BOX.items() for arg in pair]
        text = subprocess.run(
            ["pdftotext", "-f", str(page), "-l", str(page), *crop, "-raw", "-enc", "UTF-8", str(pdf), "-"],
            capture_output=True, text=True, check=True,
        ).stdout
        lines += [line for line in text.replace("\f", "").splitlines() if line]
    from_pdf = "\n".join(lines) + "\n"

    assert from_pdf == (WINDOWS / "install-command-block.txt").read_text(encoding="utf-8")
    written = dict(re.findall(r"^\$sha\['([\w-]+\.ps1)'\] =\n'([0-9A-F]{64})'$", from_pdf, flags=re.M))
    actual = {
        name: hashlib.sha256((WINDOWS / name).read_bytes()).hexdigest().upper()
        for name in ("Install-ContainerRecovery.ps1", "Start-FailedContainers.ps1")
    }
    assert written == actual
