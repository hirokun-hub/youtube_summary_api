#!/usr/bin/env python3
"""文書（Google ドキュメント）から、要る章だけを取り出す。鍵は要らない（gws を使う）。

使い方: python3 read_doc.py DOC_ID_or_URL [DOC ...] [--part summary,chapters] [--max-chars 40000]

複数の文書を渡すと同時に書き出す（1本の書き出しに1〜2分かかることがあるため。費用をまとめて読むときなど）。

--part（カンマ区切り）:
  summary     要約の本文（題名〜付録の前）。古い文書（n8n 時代）には無い
  chapters    時間指定リンクの一覧（見どころを示すのに使う）
  info        動画情報の表
  record      処理の記録（要約の費用はここ）
  description 概要欄
  transcript  文字起こし（長いので --max-chars で切る）
  all         上のすべて

文書をそのまま取ると、ほとんどがサムネイル画像の埋め込み（1本約58万字のうち約98%）。
ここで画像を除き、要る章だけを返す。
"""
from __future__ import annotations

import argparse
import os
import re
import sys
import tempfile

from concurrent.futures import ThreadPoolExecutor

from _common import gws_export

PARTS = ("summary", "chapters", "info", "record", "description", "transcript")
H2 = re.compile(r"^##\s+\**(.+?)\**\s*$")


def doc_id_of(x: str) -> str:
    m = re.search(r"/document/d/([A-Za-z0-9_-]+)", x)
    return m.group(1) if m else x


def clean(md: str) -> str:
    md = re.sub(r"(?m)^\[image\d+\]:\s*<data:[^>]*>\s*$", "", md)  # 埋め込み画像の本体
    md = re.sub(r"!\[\]\[image\d+\]", "", md)                      # 画像の置き場所
    md = re.sub(r"\\([\\`*_{}\[\]()#+\-.!$&:=|<>~])", r"\1", md)    # 書き出しの逃がし記号
    md = md.replace("**", "")
    return re.sub(r"\n{3,}", "\n\n", md).strip()


def split_sections(md: str) -> tuple[str, list[tuple[str, str]]]:
    """（H2 より前, [(H2の名前, 中身)]）に分ける。"""
    head, sections, name, buf = [], [], None, []
    for line in md.splitlines():
        m = H2.match(line)
        if m:
            if name is None:
                head = buf
            else:
                sections.append((name, "\n".join(buf).strip()))
            name, buf = m.group(1).strip(), []
        else:
            buf.append(line)
    if name is None:
        head = buf
    else:
        sections.append((name, "\n".join(buf).strip()))
    return "\n".join(head).strip(), sections


def pick(head: str, sections: list[tuple[str, str]], part: str, max_chars: int) -> str:
    names = [n for n, _ in sections]
    get = lambda key: next((body for n, body in sections if key in n), None)  # noqa: E731
    if part == "summary":
        if "付録" not in " ".join(names):
            return "（要約の章がありません。古い形式の文書か、要約に失敗した文書です。transcript を使ってください）"
        out = [head]
        for n, body in sections:
            if "付録" in n:
                break
            out.append(f"## {n}\n{body}")
        return "\n\n".join(out)
    if part == "chapters":
        appendix = get("付録") or ""
        m = re.search(r"(?s)時間指定リンク.*", appendix)
        return m.group(0) if m else "（時間指定リンクがありません）"
    key = {"info": "動画情報", "record": "処理の記録", "description": "概要欄", "transcript": "文字起こし"}[part]
    body = get(key)
    if body is None:
        return f"（「{key}」の章がありません）"
    if part == "transcript" and len(body) > max_chars:
        return body[:max_chars] + f"\n…（{len(body)}字のうち先頭 {max_chars}字。続きは --max-chars を増やす）"
    return body


def export_clean(doc: str) -> str:
    """書き出して画像を除いた Markdown を返す。応答が無く時間切れになったら1回だけやり直す。"""
    last = None
    for _ in range(2):
        with tempfile.TemporaryDirectory() as d:
            path = os.path.join(d, "doc.md")
            try:
                gws_export(doc_id_of(doc), "text/markdown", path, timeout=150)
                return clean(open(path, encoding="utf-8", errors="replace").read())
            except Exception as e:  # noqa: BLE001 — 時間切れも gws の失敗も、1回だけやり直す
                last = e
    raise RuntimeError(f"文書を読めませんでした（{doc}）: {last}")


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("docs", nargs="+")
    ap.add_argument("--part", default="summary,chapters")
    ap.add_argument("--max-chars", type=int, default=40000)
    args = ap.parse_args()
    parts = list(PARTS) if args.part == "all" else [p.strip() for p in args.part.split(",") if p.strip()]
    bad = [p for p in parts if p not in PARTS]
    if bad:
        print(f"--part に使えない名前: {bad}（使えるのは {', '.join(PARTS)}, all）", file=sys.stderr)
        return 2

    def one(doc: str) -> tuple[str, str | None, str | None]:
        try:
            return doc, export_clean(doc), None
        except RuntimeError as e:
            return doc, None, str(e)

    with ThreadPoolExecutor(max_workers=6) as ex:
        results = list(ex.map(one, args.docs))
    failed = 0
    for doc, md, err in results:
        if len(args.docs) > 1:
            print(f"########## {doc_id_of(doc)}")
        if err:
            failed += 1
            print(err)
            continue
        head, sections = split_sections(md)
        for p in parts:
            print(f"===== {p} =====")
            print(pick(head, sections, p, args.max_chars))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
