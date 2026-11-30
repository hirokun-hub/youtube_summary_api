"""youtube-research の道具が共通で使う小物。標準ライブラリだけで動かす。

接続先は環境変数で差し替えられる（試験でスタブへ向けるため）。鍵は環境変数で受け取り、
画面・ログ・例外文には出さない。鍵は `ai-vault run` が渡す（グローバルの決まり）。
"""
from __future__ import annotations

import json
import os
import subprocess
import urllib.error
import urllib.request

# 字幕・検索 API（Windows の Docker・Tailscale の中だけ）
SEARCH_API_URL = os.environ.get("YT_SEARCH_API_URL", "http://endoke-pc:10000")
# 文書化ワーカー（Tailscale serve・Tailscale の中だけ）
WORKER_URL = os.environ.get("YT_WORKER_URL", "https://endoke-pc.tailee48cd.ts.net:8445")
# 文書の保存先フォルダ「YouTube文字起こし」
DRIVE_FOLDER_ID = os.environ.get("YT_DRIVE_FOLDER_ID", "1YLBhK4IjfjxiNkC1lTuwufOV5xN7PjQt")


class ApiError(Exception):
    """HTTP の失敗。status と、返ってきた JSON（読めれば）を持つ。"""

    def __init__(self, status: int, body: dict | None, text: str):
        super().__init__(f"HTTP {status}: {text[:300]}")
        self.status = status
        self.body = body


def http_json(method: str, url: str, *, headers: dict | None = None, body: dict | None = None,
              timeout: float = 60.0) -> dict:
    """JSON を送って JSON を受け取る。2xx 以外は ApiError。"""
    data = None if body is None else json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as res:
            return json.loads(res.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as e:
        text = e.read().decode("utf-8", "replace")
        try:
            parsed = json.loads(text)
        except json.JSONDecodeError:
            parsed = None
        raise ApiError(e.code, parsed, text) from None


def require_env(name: str) -> str:
    value = os.environ.get(name, "")
    if not value:
        raise SystemExit(
            f"環境変数 {name} がありません。このコマンドは ai-vault run の内側で動かしてください"
            "（SKILL.md の「鍵の渡し方」）")
    return value


def gws_json(args: list[str], timeout: float = 60.0) -> dict:
    """gws を呼んで JSON を受け取る。失敗は RuntimeError（「0件」と取り違えないため、必ず例外にする）。"""
    proc = subprocess.run(["gws", *args], capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0:
        raise RuntimeError(f"gws が失敗しました（終了コード {proc.returncode}）: {proc.stderr.strip()[-300:]}")
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        raise RuntimeError(f"gws の出力を JSON として読めませんでした: {proc.stdout[:200]!r}") from None


def gws_export(file_id: str, mime: str, out_path: str, timeout: float = 120.0) -> None:
    proc = subprocess.run(
        ["gws", "drive", "files", "export", "--params", json.dumps({"fileId": file_id, "mimeType": mime}),
         "-o", out_path],
        capture_output=True, text=True, timeout=timeout)
    if proc.returncode != 0 or not os.path.exists(out_path) or os.path.getsize(out_path) == 0:
        raise RuntimeError(f"文書を書き出せませんでした（{file_id}）: {proc.stderr.strip()[-300:]}")


def man(n: int | None) -> str:
    """数を日本語の「万」で短く書く。"""
    if n is None:
        return "-"
    if n >= 100_000_000:
        return f"{n / 100_000_000:.1f}億"
    if n >= 10_000:
        return f"{n / 10_000:.1f}万"
    return f"{n:,}"


def print_json(obj) -> None:
    print(json.dumps(obj, ensure_ascii=False, indent=1))
