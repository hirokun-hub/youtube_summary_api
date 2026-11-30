#!/usr/bin/env python3
"""動画ID ごとに、「YouTube文字起こし」フォルダに前に作った文書があるかを確かめる。鍵は要らない（gws を使う）。

使い方: python3 check_existing.py VIDEO_ID [VIDEO_ID ...]

判定:
- 新しい文書（worker）は、公開の札 properties.video_id で探す（設計書 001-1）
- 札で使える文書が無ければ、古い文書（n8n 時代）を名前で探す。名前は「動画.YouTube_投稿日_題名_動画ID」なので、
  フォルダの文書の名前を全部読み、「_動画ID」で終わるものだけを残す（手元で比べる）。
  Drive の全文検索・名前の検索は使わない。「-」で始まる動画ID（約1%）は「その言葉を含まない」と読まれて
  ほぼ全部の文書が当たり、名前の検索も言葉の区切り方しだいで当たらないことがある（2026-11-30 実測）
- 【デザイン試作】など、試験で作った文書は数えない
- 調べられなかった動画は status=error にする。「無かった（none）」と混ぜない
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import threading
from concurrent.futures import ThreadPoolExecutor

from _common import DRIVE_FOLDER_ID, gws_json, print_json

VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
FAILED_PREFIXES = ("【文字起こし失敗】",)
OK_PREFIXES = ("【要約失敗】",)  # 文字起こしは載っている


TEST_WORDS = ("試作", "見本", "確かめ")  # 見た目の試験で作った文書の札（例【デザイン試作3】【シンプル版の見本】）


def is_test_doc(name: str) -> bool:
    """試験で作った文書か。動画の題名そのものが【】で始まることは多いので、札の中の言葉で見分ける。"""
    m = re.match(r"【([^】]*)】", name)
    return bool(m) and any(w in m.group(1) for w in TEST_WORDS)


_folder_lock = threading.Lock()
_folder_docs: list[dict] | None = None


def folder_docs() -> list[dict]:
    """フォルダの Google ドキュメントの名前を全部読む（1回だけ。最後のページまで）。読み切れなければ例外。"""
    global _folder_docs
    with _folder_lock:
        if _folder_docs is None:
            q = (f"'{DRIVE_FOLDER_ID}' in parents and mimeType = 'application/vnd.google-apps.document'"
                 " and trashed = false")
            proc = subprocess.run(
                ["gws", "drive", "files", "list", "--page-all", "--page-limit", "100", "--params",
                 json.dumps({"q": q, "fields": "nextPageToken,incompleteSearch,files(id,name,createdTime)",
                             "pageSize": 1000})],
                capture_output=True, text=True, timeout=300)
            if proc.returncode != 0:
                raise RuntimeError(f"gws が失敗しました（終了コード {proc.returncode}）: {proc.stderr.strip()[-300:]}")
            pages = [json.loads(line) for line in proc.stdout.splitlines() if line.strip().startswith("{")]
            if not pages or any(p.get("incompleteSearch") for p in pages) or pages[-1].get("nextPageToken"):
                raise RuntimeError("フォルダの一覧を最後まで読めませんでした")
            unique: dict[str, dict] = {}
            for f in (f for p in pages for f in p.get("files") or []):
                unique.setdefault(f["id"], f)  # ページをまたいで同じ文書が重複して返ることがある
            _folder_docs = list(unique.values())
        return _folder_docs


def by_name(vid: str) -> list[dict]:
    """古い文書（n8n 時代）：名前が「_動画ID」で終わる文書。"""
    return [f for f in folder_docs()
            if f.get("name", "").rstrip().endswith("_" + vid) and not is_test_doc(f.get("name", ""))]


def by_property(vid: str) -> list[dict]:
    """新しい文書に付く公開の札 properties.video_id で探す（設計書 001-1）。札の無い文書は名前で探す（by_name）。"""
    q = (f"'{DRIVE_FOLDER_ID}' in parents and trashed = false"
         f" and properties has {{ key='video_id' and value='{vid}' }}")
    res = gws_json(["drive", "files", "list", "--params",
                    json.dumps({"q": q, "fields": "files(id,name,createdTime)", "pageSize": 20})])
    return [f for f in res.get("files") or [] if not is_test_doc(f.get("name", ""))]


def entry(f: dict) -> dict:
    return {"doc_id": f["id"], "name": f["name"], "created": f.get("createdTime", "")[:10],
            "url": f"https://docs.google.com/document/d/{f['id']}/edit",
            "transcript_failed": f["name"].startswith(FAILED_PREFIXES)}


def check(vid: str) -> dict:
    try:
        docs = [entry(f) for f in by_property(vid)]
        usable = sorted((d for d in docs if not d["transcript_failed"]), key=lambda d: d["created"], reverse=True)
        if usable:
            return {"video_id": vid, "status": "acquired", "doc": usable[0], "other_docs": len(docs) - 1}
        docs += [entry(f) for f in by_name(vid)]
    except Exception as e:  # noqa: BLE001 — 何が起きても「調べられなかった」として返す
        return {"video_id": vid, "status": "error", "error": str(e)[:300]}
    usable = sorted((d for d in docs if not d["transcript_failed"]), key=lambda d: d["created"], reverse=True)
    if usable:
        return {"video_id": vid, "status": "acquired", "doc": usable[0], "other_docs": len(docs) - 1}
    if docs:
        return {"video_id": vid, "status": "failed_before", "doc": docs[0]}
    return {"video_id": vid, "status": "none"}


def main() -> int:
    # 「-」で始まる動画ID（例 -olL-f4RGrw）の前に区切りの -- が付いても受け付ける
    ids = list(dict.fromkeys(a for a in sys.argv[1:] if a != "--"))
    bad = [i for i in ids if not VIDEO_ID.match(i)]
    if not ids or bad:
        print(f"11文字の動画IDを並べてください（読めない: {bad}）", file=sys.stderr)
        return 2
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(check, ids))
    summary = {s: sum(1 for r in results if r["status"] == s) for s in ("acquired", "failed_before", "none", "error")}
    print_json({"summary": summary, "results": results})
    return 1 if summary["error"] else 0


if __name__ == "__main__":
    sys.exit(main())
