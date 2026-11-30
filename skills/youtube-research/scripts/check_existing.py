#!/usr/bin/env python3
"""動画ID ごとに、「YouTube文字起こし」フォルダに前に作った文書があるかを確かめる。鍵は要らない（gws を使う）。

使い方: python3 check_existing.py VIDEO_ID [VIDEO_ID ...]

判定:
- 全文検索で動画IDが当たった文書のうち、本当にその動画の文書だけを「取得済み」とする。
  古い文書（n8n 時代）は名前の最後に動画IDがある。新しい文書は、本文の「概要欄」より前
  （動画情報の表）に動画IDがある。概要欄には別の動画の URL も書かれるので、そこだけで当たった文書は数えない
- 【デザイン試作】など、試験で作った文書は数えない
- 調べられなかった動画は status=error にする。「無かった（none）」と混ぜない
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor

from _common import DRIVE_FOLDER_ID, gws_export, gws_json, print_json

VIDEO_ID = re.compile(r"^[A-Za-z0-9_-]{11}$")
FAILED_PREFIXES = ("【文字起こし失敗】",)
OK_PREFIXES = ("【要約失敗】",)  # 文字起こしは載っている


TEST_WORDS = ("試作", "見本", "確かめ")  # 見た目の試験で作った文書の札（例【デザイン試作3】【シンプル版の見本】）


def is_test_doc(name: str) -> bool:
    """試験で作った文書か。動画の題名そのものが【】で始まることは多いので、札の中の言葉で見分ける。"""
    m = re.match(r"【([^】]*)】", name)
    return bool(m) and any(w in m.group(1) for w in TEST_WORDS)


def body_mentions_before_description(file_id: str, vid: str) -> bool:
    with tempfile.TemporaryDirectory() as d:
        path = os.path.join(d, "doc.txt")
        gws_export(file_id, "text/plain", path)
        text = open(path, encoding="utf-8", errors="replace").read()
    head = re.split(r"(?m)^\s*概要欄\s*$", text, maxsplit=1)[0]
    return vid in head


def by_property(vid: str) -> list[dict]:
    """新しい文書に付く公開の札 properties.video_id で探す（設計書 001-1）。札の無い文書は全文検索で探す。"""
    q = (f"'{DRIVE_FOLDER_ID}' in parents and trashed = false"
         f" and properties has {{ key='video_id' and value='{vid}' }}")
    res = gws_json(["drive", "files", "list", "--params",
                    json.dumps({"q": q, "fields": "files(id,name,createdTime)", "pageSize": 20})])
    return [f for f in res.get("files") or [] if not is_test_doc(f.get("name", ""))]


def check(vid: str) -> dict:
    try:
        tagged = by_property(vid)
        if tagged:
            docs = [{"doc_id": f["id"], "name": f["name"], "created": f.get("createdTime", "")[:10],
                     "url": f"https://docs.google.com/document/d/{f['id']}/edit",
                     "transcript_failed": f["name"].startswith(FAILED_PREFIXES)} for f in tagged]
            usable = sorted((d for d in docs if not d["transcript_failed"]), key=lambda d: d["created"], reverse=True)
            if usable:
                return {"video_id": vid, "status": "acquired", "doc": usable[0], "other_docs": len(docs) - 1}
        q = f"'{DRIVE_FOLDER_ID}' in parents and trashed = false and fullText contains '{vid}'"
        res = gws_json(["drive", "files", "list", "--params",
                        json.dumps({"q": q, "fields": "files(id,name,createdTime)", "pageSize": 50})])
        files = res.get("files")
        if files is None:
            raise RuntimeError("files がありません")
        docs = []
        for f in files:
            name = f.get("name", "")
            if is_test_doc(name):
                continue
            if vid in name or body_mentions_before_description(f["id"], vid):
                docs.append({"doc_id": f["id"], "name": name, "created": f.get("createdTime", "")[:10],
                             "url": f"https://docs.google.com/document/d/{f['id']}/edit",
                             "transcript_failed": name.startswith(FAILED_PREFIXES)})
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
