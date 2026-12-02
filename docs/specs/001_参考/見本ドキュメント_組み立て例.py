"""【参考資料・実行しない】設計書 001 の見本ドキュメント（A12W など）を作ったときのスクリプト。
見た目の数値（文字の大きさ・行間・余白・表の列幅の見積もり）と、本文の並び順の「正解」を示すために置く。
実装では、このファイルを読み込まず、設計書 001 の「document_builder」の責務として書き直すこと。
採用パターンは A12W（本文12pt・行間1.3・Noto Sans JP・見出し太字・表の列幅を中身に合わせる）。
元の使い方: venv/bin/python make_sample.py <t10dir> <id> <pattern> <out.html>
"""
import datetime as dt
import html
import json
import re
import sys
import unicodedata

from markdown_it import MarkdownIt

T, vid_id, pat, out = sys.argv[1:5]
api = json.load(open(f"{T}/api/{vid_id}.json", encoding="utf-8"))
res = json.load(open(f"{T}/out_H4/{vid_id}.json", encoding="utf-8"))["data"]
meta = json.load(open(f"{T}/out_H4/{vid_id}_meta.json", encoding="utf-8"))
md = MarkdownIt("commonmark").enable("table")
esc = lambda s: html.escape(str(s if s is not None else ""))
RATE = 155  # 1ドル=155円（仮）
TODAY = dt.date(2026, 11, 28)


def link(s):
    return re.sub(r"(https?://[^\s<>\"']+)", r'<a href="\1">\1</a>', esc(s))


def man(n):
    n = int(n)
    if n >= 100_000_000:
        return f"{n / 100_000_000:.1f}億"
    if n >= 10_000:
        return f"{n / 10_000:.1f}万"
    return f"{n:,}"


title = api["title"]
ch = api.get("channel_name") or ""
up = api.get("upload_date") or ""
up_d = dt.date.fromisoformat(up)
days = max(1, (TODAY - up_d).days)
views, likes, subs = int(api.get("view_count") or 0), int(api.get("like_count") or 0), int(api.get("channel_follower_count") or 0)
like_rate = 100 * likes / views if views else 0
per_day = views / days
reach = views / subs if subs else 0
yen = meta["cost_usd"] * RATE
sec = meta["steps"][0]["elapsed_sec"]
vid = re.search(r"v=([A-Za-z0-9_-]{11})", api["webpage_url"]).group(1)

# ---- 冒頭の情報（パターンごとに変える部分） ----
line1 = f"<p><b>チャンネル</b> {esc(ch)} ｜ <b>投稿日</b> {esc(up)} ｜ <b>長さ</b> {esc(api.get('duration_string'))}</p>"
if pat == "A":
    head = line1
elif pat in ("A14", "A16", "A13a", "A13b", "A13N", "A12N", "A12W"):
    B = lambda s: f'<span style="font-weight:bold">{s}</span>'
    head = (f"<p>{B('チャンネル')}：{esc(ch)}</p><p>{B('投稿日')}：{esc(up)}</p>"
            f"<p>{B('長さ')}：{esc(api.get('duration_string'))}</p>")
elif pat in ("B", "F"):
    head = line1 + (f"<p><b>再生</b> {man(views)}回 ｜ <b>高評価</b> {likes:,}（再生の{like_rate:.2f}%） ｜ "
                    f"<b>1日あたり</b> 約{man(round(per_day))}回</p>")
elif pat == "C":
    rows = [
        ("チャンネル", f"{ch}（登録者 {man(subs)}人）"),
        ("投稿日", f"{up}（{days}日前）"),
        ("長さ", api.get("duration_string")),
        ("再生回数", f"{man(views)}回（1日あたり 約{man(round(per_day))}回／登録者数の{reach:.1f}倍）"),
        ("高評価", f"{likes:,}（再生の{like_rate:.2f}%）"),
        ("要約", f"{sec:.0f}秒・約{yen:.1f}円"),
    ]
    head = "<table>" + "".join(f"<tr><td><b>{esc(k)}</b></td><td>{esc(v)}</td></tr>" for k, v in rows) + "</table>"
else:
    raise SystemExit("pattern")

# ---- 本文 ----
def chapters_html():
    items = []
    for c in res["chapters"]:
        s = c["start"].strip()
        m = re.fullmatch(r"(?:(\d+):)?(\d{1,2}):(\d{2})", s)
        if not m:
            continue
        h, mi, se = int(m.group(1) or 0), int(m.group(2)), int(m.group(3))
        sec_ = h * 3600 + mi * 60 + se
        disp = f"{h}:{mi:02d}:{se:02d}" if h else f"{mi:02d}:{se:02d}"  # 表示をそろえる
        items.append(f'<li><a href="https://youtu.be/{vid}?t={sec_}">[{disp}]</a> : {esc(c["label"])}</li>')
    return "<ul>" + "".join(items) + "</ul>"


FIT = pat == "A12W"  # 表の列幅を中身に合わせる


def text_w(s, size):  # 文字幅の見積もり（全角=1字分、半角=0.52字分）
    return sum(size * (1.0 if unicodedata.east_asian_width(c) in "WF" else 0.52) for c in str(s))


def table(rows):
    if not FIT:
        return "<table><tr><th>項目</th><th>内容</th></tr>" + "".join(
            f"<tr><td>{esc(k)}</td><td>{link(v)}</td></tr>" for k, v in rows) + "</table>"
    size, pad, cap = 11, 5, 468.0  # 表の文字 11pt・左右の余白 5pt・合計幅の上限（今の表の幅）
    w0 = max(text_w(x, size) for x in ["項目"] + [k for k, _ in rows]) + 2 * pad + 4
    w1 = max(text_w(x, size) for x in ["内容"] + [v for _, v in rows]) + 2 * pad + 4
    w1 = min(w1, cap - w0)
    c = lambda w: f'style="width:{w:.0f}pt;padding:2pt {pad}pt;"'
    return (f"<table><tr><th {c(w0)}>項目</th><th {c(w1)}>内容</th></tr>" + "".join(
        f"<tr><td {c(w0)}>{esc(k)}</td><td {c(w1)}>{link(v)}</td></tr>" for k, v in rows) + "</table>")


info_rows = [
    ("タイトル", title), ("チャンネル", ch), ("チャンネルID", api.get("channel_id")), ("登録者数", f"{subs:,}"),
    ("投稿日", up), ("動画時間", api.get("duration_string")), ("再生回数", f"{views:,}"), ("高評価数", f"{likes:,}"),
    ("字幕言語", api.get("transcript_language")), ("自動生成字幕", api.get("is_generated")),
    ("動画URL", api.get("webpage_url")), ("サムネイル", api.get("thumbnail_url")),
]
desc = "".join(f"<p>{link(b).replace(chr(10), '<br>')}</p>" for b in re.split(r"\n\n+", api.get("description") or "") if b.strip())
tags = api.get("tags") or []
cats = api.get("categories") or []
ul = lambda xs: ("<ul>" + "".join(f"<li>{esc(x)}</li>" for x in xs) + "</ul>") if xs else "<p>（なし）</p>"
q = api.get("quota") or {}
proc_rows = [
    ("要約のAI", "gpt-6.1-terra（考える量 high・長さ high）"), ("要約にかかった時間", f"{sec:.1f}秒"),
    ("要約の費用", f"${meta['cost_usd']:.4f}（約{yen:.1f}円、1ドル={RATE}円で計算）"),
    ("字幕API 本日消費units", q.get("consumed_units_today")), ("字幕API 推定残量", q.get("remaining_units_estimate")),
]
transcript = "".join(f"<p>{esc(l.strip())}</p>" for l in (api.get("transcript") or "").split("\n") if l.strip())

if pat == "F":
    h1 = f"<h1>【文字起こし失敗】{esc(title)}</h1>"
    notice = ("<p><b>⚠ この動画は文字起こしに失敗しました。</b>要約と文字起こしはありません。</p>"
              "<p>理由：字幕が取得できませんでした（TRANSCRIPT_DISABLED）／試した回数：2回（11/28 18:31・18:47）</p>"
              "<p>（※これは見本です。実際の失敗ではありません）</p>")
    body = (h1 + head + notice + f"<h2>動画情報</h2>{table(info_rows[:8] + info_rows[10:])}"
            f"<h2>概要欄</h2>{desc}<h2>タグ</h2>{ul(tags)}<h2>カテゴリ</h2>{ul(cats)}")
else:
    summary = md.render(res["summary_markdown"])
    appendix = (f"<h2>付録：動画・チャンネル情報</h2><ul><li>動画：<a href=\"{esc(api['webpage_url'])}\">{esc(title)}</a></li>"
                f"<li>概要：{esc(res['overview'])}</li></ul><h3>YouTube時間指定リンクリスト</h3>{chapters_html()}")
    body = (f"<h1>{esc(title)}</h1>{head}{summary}{appendix}<h2>動画情報</h2>{table(info_rows)}"
            f"<h2>概要欄</h2>{desc}<h2>タグ</h2>{ul(tags)}<h2>カテゴリ</h2>{ul(cats)}"
            f"<h2>処理の記録</h2>{table(proc_rows)}<h2>文字起こし</h2>{transcript}")
# 文字の大きさ（A14=本文14pt、A16=本文16pt）
if pat in ("A14", "A16", "A13a", "A13b", "A13N", "A12N", "A12W"):
    base = {"A14": 14, "A16": 16, "A13a": 13, "A13b": 13, "A13N": 13, "A12N": 12, "A12W": 12}[pat]
    lhv = {"A14": 1.5, "A16": 1.5, "A13a": 1.15, "A13b": 1.3, "A13N": 1.3, "A12N": 1.3, "A12W": 1.3}[pat]
    ff = "font-family:'Noto Sans JP';" if pat in ("A13N", "A12N", "A12W") else ""
    sz = {"p": base, "li": base, "td": base - 1, "th": base - 1, "h1": base + 9, "h2": base + 4, "h3": base + 1}
    for tag, s in sz.items():
        extra = f"line-height:{lhv};margin:0 0 6pt 0;" if tag in ("p", "li") else (f"line-height:{lhv};" if tag in ("td", "th") else "margin:12pt 0 4pt 0;")
        bw = "font-weight:bold;" if (pat in ("A13N", "A12N", "A12W") and tag in ("h1", "h2", "h3", "th")) else ""
        add = f"font-size:{s}pt;{extra}{ff}{bw}"
        body = re.sub(rf'<{tag} style="', f'<{tag} style="{add}', body)  # 幅などを先に書いたセル
        body = re.sub(rf"<{tag}(?=[>])", f'<{tag} style="{add}"', body)
    body = body.replace("<strong>", f'<span style="font-weight:bold;{ff}">').replace("</strong>", "</span>")
open(out, "w", encoding="utf-8").write(f'<!DOCTYPE html><html><head><meta charset="UTF-8"><title>{esc(title)}</title></head><body>{body}</body></html>')
print(json.dumps({"vid": vid, "title": title, "channel": ch, "date": up}, ensure_ascii=False))
