"""E2E-05（設計書002 step 3）：手順書がドライブにある。

実行環境：デプロイ後（Google ドライブ）。上げた先のファイルは、ドライブにしか無いため。
2026-12-11 に合格。そのあと、手順書を使わずに導入を済ませたので、ユーザーの決定で PDF をごみ箱へ移した（今動かすと失敗する）。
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

# 命令のかたまりを直したので、作り直した版（前の版は上書きせず、ドライブに残してある）
NAME = "002_再起動後の入れ物の自動復帰_手順書_v2.pdf"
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
    assert pages == 1 + len(CODE_PAGES)
    # ページごとの大きさを読む（1ページ目だけでなく、全ページが 16:9）
    sizes = subprocess.run(
        ["pdfinfo", "-f", "1", "-l", str(pages), str(pdf)], capture_output=True, text=True, check=True
    ).stdout
    found = re.findall(r"^Page\s+(\d+) size:\s+([\d.]+) x ([\d.]+)", sizes, flags=re.M)
    assert [int(n) for n, _, _ in found] == list(range(1, pages + 1))
    for number, width, height in found:
        assert abs(float(width) / float(height) - 16 / 9) < 0.01, f"{number}ページ目が 16:9 ではありません"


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
