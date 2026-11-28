"""document_builder：要約ドキュメントと失敗ドキュメントの名前・HTML・サムネイル候補を組み立てる（設計書001 §5-3・§5-4）。

外と通信しない。見た目の数値の正解は見本 A12W（docs/specs/001_参考/見本ドキュメント_組み立て例.py）。
安全：入力の文字はすべて HTML エスケープする。AI の Markdown は生の HTML と画像を無効にして変換し、リンクは http・https だけにする。
"""

import html
import re
import unicodedata
from datetime import datetime, timedelta, timezone

from markdown_it import MarkdownIt

from docs_worker.job_store import DocKind
from docs_worker.models import DocumentDraft, reason_label

# --- 見た目の数値（§5-4） ---
FONT_FAMILY = "font-family:'Noto Sans JP';"
BODY_PT = 12
TABLE_PT = 11
LINE_HEIGHT = 1.3
HEADING_PT = {"h1": 21, "h2": 16, "h3": 13, "h4": 13, "h5": 13, "h6": 13}
TABLE_MAX_WIDTH_PT = 300.0  # iPhone の画面に収まる幅（2026-11-29 ユーザー確定。前は 468pt で右がはみ出した）
TABLE_BORDER = "border:0.75pt solid #d0d5dd;"  # 薄いグレーの細い線
TABLE_HEADER_BG = "background-color:#eef1f5;"  # 見出しの行の薄いグレーの背景
# 表のすぐ後の小さな空の段落（次の文章が表にくっつかないように）
TABLE_SPACER = '<p style="font-size:6pt;line-height:1.0;margin:0;"></p>'
CELL_PAD_PT = 5
HALF_WIDTH_RATIO = 0.52
THUMBNAIL_NAMES = ("maxresdefault", "sddefault", "hqdefault", "mqdefault")

NAME_SEPARATOR = " ｜ "
PREFIX_CAPTION_FAILED = "【文字起こし失敗】"
PREFIX_SUMMARY_FAILED = "【要約失敗】"
SUMMARY_MODEL_LABEL = "gpt-6.1-terra（考える量 high・長さ high）"

_JST = timezone(timedelta(hours=9))
_URL_RE = re.compile(r"https?://[^\s<>\"']+")
_TIME_RE = re.compile(r"(?:(\d+):)?(\d{1,3}):(\d{2})")
_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")


def _esc(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _bold(inner_html: str) -> str:
    # <b>・<strong> は Drive の変換で太字にならないので span を使う
    return f'<span style="font-weight:bold">{inner_html}</span>'


def _linkify(text) -> str:
    """文字をエスケープし、http・https の URL だけをリンクにする。"""
    raw = "" if text is None else str(text)
    out, pos = [], 0
    for match in _URL_RE.finditer(raw):
        out.append(_esc(raw[pos:match.start()]))
        url = match.group(0)
        out.append(f'<a href="{_esc(url)}">{_esc(url)}</a>')
        pos = match.end()
    out.append(_esc(raw[pos:]))
    return "".join(out)


def _markdown() -> MarkdownIt:
    md = MarkdownIt("commonmark", {"html": False}).enable("table").disable("image")
    md.validateLink = lambda url: url.strip().lower().startswith(("http://", "https://"))
    return md


_MD = _markdown()


# --- 表の列幅（§5-4） ---

def text_width_pt(text, size: float) -> float:
    """文字幅の見積もり（全角1文字＝文字の大きさ、半角1文字＝その 0.52倍）。"""
    return sum(size * (1.0 if unicodedata.east_asian_width(c) in "WF" else HALF_WIDTH_RATIO) for c in str(text))


def column_widths(columns: list[list[str]], size: float = TABLE_PT) -> list[float]:
    """列ごとの幅。左の列は項目名の一番長い幅、ほかの列は中身の幅。合計 300pt を超える分は右の列を縮める（左は上限の半分まで）。"""
    natural = [max((text_width_pt(c, size) for c in col), default=0) + 2 * CELL_PAD_PT + 4 for col in columns]
    if sum(natural) <= TABLE_MAX_WIDTH_PT:
        return natural
    widths = list(natural)
    widths[0] = min(widths[0], TABLE_MAX_WIDTH_PT / 2)
    rest_natural = sum(natural[1:])
    room = TABLE_MAX_WIDTH_PT - widths[0]
    if rest_natural > 0:
        widths[1:] = [w * room / rest_natural if rest_natural > room else w for w in natural[1:]]
    return widths


def _cell_style(width: float) -> str:
    return f"width:{width:.0f}pt;padding:2pt {CELL_PAD_PT}pt;"


def _table(rows: list[tuple[str, object]], header=("項目", "内容")) -> str:
    keys = [header[0]] + [k for k, _ in rows]
    values = [header[1]] + ["" if v is None else str(v) for _, v in rows]
    w0, w1 = column_widths([keys, values])
    s0, s1 = _cell_style(w0), _cell_style(w1)
    body = "".join(f'<tr><td style="{s0}">{_esc(k)}</td><td style="{s1}">{_linkify(v)}</td></tr>'
                   for k, v in zip(keys[1:], values[1:]))
    return (f'<table><tr><th style="{s0}">{_esc(header[0])}</th><th style="{s1}">{_esc(header[1])}</th></tr>'
            f"{body}</table>")


def render_markdown(text: str) -> str:
    """AI の Markdown を HTML にする。生の HTML・画像は無効。表には列幅を付ける。"""
    tokens = _MD.parse(text or "")
    i = 0
    while i < len(tokens):
        if tokens[i].type != "table_open":
            i += 1
            continue
        j = i
        cells: list[tuple[int, int]] = []  # (token index of th/td_open, column)
        col = 0
        while tokens[j].type != "table_close":
            t = tokens[j]
            if t.type == "tr_open":
                col = 0
            elif t.type in ("th_open", "td_open"):
                cells.append((j, col))
                col += 1
            j += 1
        n_cols = max((c for _, c in cells), default=-1) + 1
        columns: list[list[str]] = [[] for _ in range(n_cols)]
        for idx, c in cells:
            columns[c].append(tokens[idx + 1].content if tokens[idx + 1].type == "inline" else "")
        widths = column_widths(columns)
        for idx, c in cells:
            existing = tokens[idx].attrGet("style") or ""
            tokens[idx].attrSet("style", _cell_style(widths[c]) + existing)
        i = j + 1
    html_out = _MD.renderer.render(tokens, _MD.options, {})
    # 表の中のタグの間の改行を取る（Drive が見出しの行の最後の欄に空の1行として取り込むため。E2E-07 で実測）
    return re.sub(r"<table>.*?</table>", lambda m: re.sub(r">\s+<", "><", m.group(0)), html_out, flags=re.S)


# --- 時間指定リンク（§5-4） ---

def normalize_chapter_time(start: str, duration_seconds: int | None) -> tuple[int, str] | None:
    """[秒, 表示] を返す。1時間未満は mm:ss、1時間以上は h:mm:ss。読めない・長さを超えるものは None。"""
    match = _TIME_RE.fullmatch((start or "").strip())
    if not match:
        return None
    hours, minutes, seconds = int(match.group(1) or 0), int(match.group(2)), int(match.group(3))
    if seconds >= 60 or (match.group(1) is not None and minutes >= 60):
        return None
    total = hours * 3600 + minutes * 60 + seconds
    if duration_seconds and total > duration_seconds:
        return None
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return total, (f"{h}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}")


def _chapters_html(chapters: list[dict], video_id: str, duration_seconds: int | None) -> str:
    items = []
    for chapter in chapters or []:
        parsed = normalize_chapter_time(str(chapter.get("start", "")), duration_seconds)
        if parsed is None:
            continue
        seconds, display = parsed
        items.append(f'<li><a href="https://youtu.be/{video_id}?t={seconds}">[{display}]</a> : '
                     f'{_esc(chapter.get("label"))}</li>')
    return "<ul>" + "".join(items) + "</ul>" if items else "<p>（なし）</p>"


# --- 名前・共通の部品 ---

def _check_video_id(video_id: str) -> str:
    if not _VIDEO_ID_RE.fullmatch(video_id or ""):
        raise ValueError("動画IDの形が正しくありません")
    return video_id


def thumbnail_candidates(video_id: str) -> list[str]:
    return [f"https://i.ytimg.com/vi/{video_id}/{name}.jpg" for name in THUMBNAIL_NAMES]


def _title(meta: dict, video_id: str) -> str:
    return str(meta.get("title") or f"YouTube動画 {video_id}")


def document_name(meta: dict, video_id: str, prefix: str = "") -> str:
    parts = [_title(meta, video_id)]
    for key in ("channel_name", "upload_date"):
        if meta.get(key):
            parts.append(str(meta[key]))
    return prefix + NAME_SEPARATOR.join(parts)


def _head_lines(meta: dict) -> str:
    lines = []
    for label, key in (("チャンネル", "channel_name"), ("投稿日", "upload_date"), ("長さ", "duration_string")):
        if meta.get(key):
            lines.append(f"<p>{_bold(label)}：{_esc(meta.get(key))}</p>")
    return "".join(lines)


def _int_text(value) -> str:
    try:
        return f"{int(value):,}"
    except (TypeError, ValueError):
        return ""


def _info_rows(meta: dict, video_id: str, with_caption: bool) -> list[tuple[str, object]]:
    rows = [
        ("タイトル", meta.get("title")), ("チャンネル", meta.get("channel_name")),
        ("チャンネルID", meta.get("channel_id")), ("登録者数", _int_text(meta.get("channel_follower_count"))),
        ("投稿日", meta.get("upload_date")), ("動画時間", meta.get("duration_string")),
        ("再生回数", _int_text(meta.get("view_count"))), ("高評価数", _int_text(meta.get("like_count"))),
    ]
    if with_caption:
        rows += [("字幕言語", meta.get("transcript_language")), ("自動生成字幕", meta.get("is_generated"))]
    rows += [("動画URL", f"https://www.youtube.com/watch?v={video_id}"), ("サムネイル", meta.get("thumbnail_url"))]
    return rows


def _paragraphs(text) -> str:
    blocks = [b for b in re.split(r"\n\s*\n+", str(text or "")) if b.strip()]
    if not blocks:
        return "<p>（なし）</p>"
    return "".join("<p>" + "<br>".join(_linkify(line) for line in b.split("\n")) + "</p>" for b in blocks)


def _list(values) -> str:
    values = [v for v in (values or []) if str(v).strip()]
    if not values:
        return "<p>（なし）</p>"
    return "<ul>" + "".join(f"<li>{_esc(v)}</li>" for v in values) + "</ul>"


def _transcript(text) -> str:
    lines = [line.strip() for line in str(text or "").split("\n") if line.strip()]
    return "".join(f"<p>{_esc(line)}</p>" for line in lines) or "<p>（なし）</p>"


def _metadata_sections(meta: dict, video_id: str, with_caption: bool) -> str:
    return (f"<h2>動画情報</h2>{_table(_info_rows(meta, video_id, with_caption))}"
            f"<h2>概要欄</h2>{_paragraphs(meta.get('description'))}"
            f"<h2>タグ</h2>{_list(meta.get('tags'))}"
            f"<h2>カテゴリ</h2>{_list(meta.get('categories'))}")


# --- 見た目の適用（見本 A12W と同じ書き方） ---

def apply_styles(body: str) -> str:
    # pre（AI の要約のコードの囲み）も本文と同じにする。Drive は pre・code を Courier・行間なしに変換するため（E2E-07 で実測）
    sizes = {"p": BODY_PT, "li": BODY_PT, "pre": BODY_PT, "td": TABLE_PT, "th": TABLE_PT, **HEADING_PT}
    for tag, size in sizes.items():
        if tag in ("p", "li", "pre"):
            extra = f"line-height:{LINE_HEIGHT};margin:0 0 6pt 0;"
        elif tag in ("td", "th"):
            extra = f"line-height:{LINE_HEIGHT};"
        else:
            extra = "margin:12pt 0 4pt 0;"
        bold = "font-weight:bold;" if tag.startswith("h") or tag == "th" else ""
        table_look = TABLE_BORDER + (TABLE_HEADER_BG if tag == "th" else "") if tag in ("td", "th") else ""
        add = f"font-size:{size}pt;{extra}{FONT_FAMILY}{bold}{table_look}"
        body = re.sub(rf'<{tag} style="', f'<{tag} style="{add}', body)   # 幅などを先に書いたセル
        body = re.sub(rf"<{tag}(?=[>])", f'<{tag} style="{add}"', body)
    body = body.replace("<strong>", f'<span style="font-weight:bold;{FONT_FAMILY}">').replace("</strong>", "</span>")
    body = body.replace('<span style="font-weight:bold">', f'<span style="font-weight:bold;{FONT_FAMILY}">')
    body = re.sub(r"<code(?=[ >])", f'<code style="{FONT_FAMILY}"', body)
    # 表の後の余白は、スタイルを付け終えてから入れる（本文の段落の規則を当てないため）
    return body.replace("</table>", "</table>" + TABLE_SPACER)


def _wrap(title: str, body: str) -> str:
    return (f'<!DOCTYPE html><html><head><meta charset="UTF-8"><title>{_esc(title)}</title></head>'
            f"<body>{apply_styles(body)}</body></html>")


# --- 外から使う操作 ---

def build_summary_document(caption: dict, summary: dict, record: dict, video_id: str) -> DocumentDraft:
    """要約ドキュメント。record は summary_seconds・cost_usd・jpy_per_usd（と字幕 API の quota）。"""
    video_id = _check_video_id(video_id)
    title = _title(caption, video_id)
    duration = caption.get("duration") if isinstance(caption.get("duration"), int) else None
    rate = float(record.get("jpy_per_usd") or 155)
    cost = float(record.get("cost_usd") or 0.0)
    quota = caption.get("quota") or {}
    proc_rows = [
        ("要約のAI", SUMMARY_MODEL_LABEL),
        ("要約にかかった時間", f"{float(record.get('summary_seconds') or 0):.1f}秒"),
        ("要約の費用", f"${cost:.4f}（約{cost * rate:.1f}円、1ドル={rate:g}円で計算）"),
        ("字幕API 本日消費units", quota.get("consumed_units_today")),
        ("字幕API 推定残量", quota.get("remaining_units_estimate")),
    ]
    appendix = (f'<h2>付録：動画・チャンネル情報</h2><ul><li>動画：<a href="https://www.youtube.com/watch?v={video_id}">'
                f"{_esc(title)}</a></li><li>概要：{_esc(summary.get('overview'))}</li></ul>"
                f"<h3>YouTube時間指定リンクリスト</h3>{_chapters_html(summary.get('chapters') or [], video_id, duration)}")
    body = (f"<h1>{_esc(title)}</h1>{_head_lines(caption)}{render_markdown(summary.get('summary_markdown') or '')}"
            f"{appendix}{_metadata_sections(caption, video_id, with_caption=True)}"
            f"<h2>処理の記録</h2>{_table(proc_rows)}<h2>文字起こし</h2>{_transcript(caption.get('transcript'))}")
    return DocumentDraft(name=document_name(caption, video_id), html=_wrap(title, body), video_id=video_id,
                         thumbnail_candidates=thumbnail_candidates(video_id))


def _failure_times(failure_history: list[dict], stage: str) -> str:
    times = []
    for entry in failure_history or []:
        if entry.get("stage") != stage:
            continue
        try:
            times.append(datetime.fromisoformat(entry["at"]).astimezone(_JST).strftime("%m/%d %H:%M"))
        except (KeyError, ValueError, TypeError):
            continue
    return "・".join(times[-2:]) or "不明"


def build_failure_document(caption_or_none: dict | None, failure_history: list[dict], kind: str,
                           video_id: str) -> DocumentDraft:
    """【文字起こし失敗】か【要約失敗】のドキュメント。要約は載せない。要約失敗のときだけ文字起こしを載せる。"""
    video_id = _check_video_id(video_id)
    meta = caption_or_none or {}
    if kind == DocKind.SUMMARY_FAILED:
        prefix, stage = PREFIX_SUMMARY_FAILED, "summary"
        notice = "この動画は要約に失敗しました。要約はありません（文字起こしは最後に載せています）。"
    elif kind == DocKind.CAPTION_FAILED:
        prefix, stage = PREFIX_CAPTION_FAILED, "caption"
        notice = "この動画は文字起こしに失敗しました。要約と文字起こしはありません。"
    else:
        raise ValueError("失敗ドキュメントの種類が正しくありません")
    entries = [e for e in failure_history or [] if e.get("stage") == stage]
    code = entries[-1].get("error_code") if entries else None
    title = _title(meta, video_id)
    body = (f"<h1>{_esc(prefix + title)}</h1>{_head_lines(meta)}"
            f"<p>{_bold('⚠ ' + _esc(notice))}</p>"
            f"<p>理由：{_esc(reason_label(code))}（{_esc(code or '不明')}）</p>"
            f"<p>失敗した日時：{_esc(_failure_times(failure_history, stage))}</p>")
    if meta:
        body += _metadata_sections(meta, video_id, with_caption=kind == DocKind.SUMMARY_FAILED)
    if kind == DocKind.SUMMARY_FAILED:
        body += f"<h2>文字起こし</h2>{_transcript(meta.get('transcript'))}"
    return DocumentDraft(name=document_name(meta, video_id, prefix), html=_wrap(prefix + title, body),
                         video_id=video_id, thumbnail_candidates=thumbnail_candidates(video_id))
