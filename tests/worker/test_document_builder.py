"""設計書001 step 5-1: document_builder（名前・並び・見た目の数値・列幅・時間リンク・安全）。"""

import re

import pytest

from docs_worker import document_builder as db
from docs_worker.job_store import DocKind

VID = "dQw4w9WgXcQ"
CAPTION = {
    "title": "テスト<script>alert(1)</script>動画",
    "channel_name": "テストch",
    "channel_id": "UCabc",
    "channel_follower_count": 12345,
    "upload_date": "2026-11-20",
    "duration": 3725,
    "duration_string": "1:02:05",
    "view_count": 1000,
    "like_count": 10,
    "thumbnail_url": "https://i.ytimg.com/vi/dQw4w9WgXcQ/maxresdefault.jpg",
    "description": "概要の1段落目 https://example.com/a?x=1&y=2\n2行目\n\n<script>bad()</script>",
    "tags": ["AI", "<b>tag</b>"],
    "categories": ["Education"],
    "transcript_language": "ja",
    "is_generated": True,
    "transcript": "[00:00:01] こんにちは\n[00:00:05] 本題です <img src=x>",
    "quota": {"consumed_units_today": 12, "remaining_units_estimate": 9988},
}
SUMMARY = {
    "summary_markdown": (
        "## 結論\n**大事な点**です。<script>evil()</script>\n\n"
        "![外の画像](https://example.com/a.png)\n\n"
        "[危ないリンク](javascript:alert(1)) と [良いリンク](https://example.com/ok)\n\n"
        "| 項目 | 内容 |\n|---|---|\n| 短い | とても長い説明がここに入ります。とても長い説明がここに入ります。とても長い説明がここに入ります。とても長い説明 |\n"
    ),
    "overview": "概要です",
    "chapters": [
        {"start": "00:00:52", "label": "始まり"},
        {"start": "1:02:03", "label": "終わり"},
        {"start": "2:00:00", "label": "長さ超え"},
        {"start": "あとで", "label": "読めない"},
        {"start": "05:61", "label": "秒が変"},
    ],
}
RECORD = {"summary_seconds": 41.25, "cost_usd": 0.0231, "jpy_per_usd": 155}
HISTORY = [
    {"stage": "caption", "error_code": "TRANSCRIPT_DISABLED", "at": "2026-11-28T09:31:00+00:00"},
    {"stage": "caption", "error_code": "TRANSCRIPT_DISABLED", "at": "2026-11-28T09:47:00+00:00"},
]


@pytest.fixture
def doc():
    return db.build_summary_document(CAPTION, SUMMARY, RECORD, VID)


def _body(draft):
    return draft.html.split("<body>", 1)[1]


# --- 名前 ---

def test_db_names():
    meta = {"title": "タイトル", "channel_name": "ch", "upload_date": "2026-11-20"}
    assert db.build_summary_document(meta, SUMMARY, RECORD, VID).name == "タイトル ｜ ch ｜ 2026-11-20"
    assert db.build_failure_document(meta, HISTORY, DocKind.CAPTION_FAILED, VID).name == "【文字起こし失敗】タイトル ｜ ch ｜ 2026-11-20"
    assert db.build_failure_document(meta, HISTORY, DocKind.SUMMARY_FAILED, VID).name == "【要約失敗】タイトル ｜ ch ｜ 2026-11-20"


def test_db_name_without_metadata():
    assert db.build_failure_document(None, HISTORY, DocKind.CAPTION_FAILED, VID).name == f"【文字起こし失敗】YouTube動画 {VID}"


# --- 本文の並び ---

def test_db_body_order(doc):
    body = _body(doc)
    order = ["<h1", "チャンネル</span>：", "投稿日</span>：", "長さ</span>：", "結論", "付録：動画・チャンネル情報",
             "YouTube時間指定リンクリスト", ">動画情報<", ">概要欄<", ">タグ<", ">カテゴリ<", ">処理の記録<", ">文字起こし<"]
    positions = [body.index(marker) for marker in order]
    assert positions == sorted(positions)


# --- §5-4 の数値 ---

def test_db_style_numbers(doc):
    body = _body(doc)
    paragraphs = re.findall(r"<p[ >][^>]*>", body.replace(db.TABLE_SPACER, ""))  # 表の後の余白の段落は除く
    assert paragraphs
    for p in paragraphs:
        assert "font-size:12pt;line-height:1.3;margin:0 0 6pt 0;font-family:'Noto Sans JP';" in p
    for li in re.findall(r"<li[ >][^>]*>", body):
        assert "font-size:12pt;line-height:1.3;" in li
    for cell in re.findall(r"<t[dh][ >][^>]*>", body):
        assert "font-size:11pt;line-height:1.3;font-family:'Noto Sans JP';" in cell
    for th in re.findall(r"<th[ >][^>]*>", body):
        assert "font-weight:bold" in th
    assert re.search(r"<h1 style=\"font-size:21pt;margin:12pt 0 4pt 0;font-family:'Noto Sans JP';font-weight:bold;\"", body)
    assert re.search(r"<h2 style=\"font-size:16pt;[^\"]*font-weight:bold;\"", body)
    assert re.search(r"<h3 style=\"font-size:13pt;[^\"]*font-weight:bold;\"", body)
    assert "<strong>" not in body and "<b>" not in body
    assert "<span style=\"font-weight:bold;font-family:'Noto Sans JP';\">大事な点</span>" in body


def test_db_code_block_and_inline_code_use_body_style():
    """AI の要約にコードの囲み（```）や `コード` があっても、本文と同じ見た目にする（§5-4。E2E-07 で Courier・行間なしを実測）。"""
    summary = dict(SUMMARY, summary_markdown="## 例\n\n```python\nx = '山田'\nprint(x)\n```\n\n本文の `x` です。")
    body = _body(db.build_summary_document(CAPTION, summary, RECORD, VID))
    pres = re.findall(r"<pre[ >][^>]*>", body)
    assert pres
    for pre in pres:
        assert "font-size:12pt;line-height:1.3;margin:0 0 6pt 0;font-family:'Noto Sans JP';" in pre
    codes = re.findall(r"<code[ >][^>]*>", body)
    assert len(codes) == 2
    for code in codes:
        assert "font-family:'Noto Sans JP';" in code
    assert "x = &#x27;山田&#x27;" in body or "x = &#39;山田&#39;" in body or "x = '山田'" in body


def test_db_table_look_borders_header_background_and_spacing(doc):
    """表の見た目（§5-4。2026-11-29 ユーザーが見本 B で確定）：薄いグレーの線・見出しの行の背景・表の後の余白。"""
    body = _body(doc)
    for cell in re.findall(r"<t[dh][ >][^>]*>", body):
        assert "border:0.75pt solid #d0d5dd;" in cell
    for th in re.findall(r"<th[ >][^>]*>", body):
        assert "background-color:#eef1f5;" in th
    for td in re.findall(r"<td[ >][^>]*>", body):
        assert "background-color" not in td
    assert body.count("</table>") == body.count('</table><p style="font-size:6pt;line-height:1.0;margin:0;"></p>')


def test_db_markdown_table_has_no_whitespace_between_tags(doc):
    """AI の表の HTML のタグの間に改行があると、Drive が見出しの行の最後の欄に空の1行として取り込む（E2E-07 で実測）。"""
    first_table = re.search(r"<table>.*?</table>", _body(doc), re.S).group(0)
    assert not re.search(r">\s+<", first_table)


# --- 表の列幅 ---

def _table_widths(table_html):
    rows = re.findall(r"<tr>(.*?)</tr>", table_html, re.S)
    first = re.findall(r"width:(\d+)pt", rows[0])
    return [int(w) for w in first]


def test_db_table_widths(doc):
    body = _body(doc)
    tables = re.findall(r"<table>.*?</table>", body, re.S)
    assert len(tables) == 3  # 要約の中の表・動画情報・処理の記録
    for table in tables:
        widths = _table_widths(table)
        assert sum(widths) <= 301  # 300pt（四捨五入の分だけ余裕。iPhone の画面に収まる幅）
        assert widths[0] <= 150
        assert "padding:2pt 5pt;" in table
    # 左の列は項目名の一番長い幅に合わせる（「字幕API 本日消費units」）
    proc = tables[2]
    expected_left = db.text_width_pt("字幕API 本日消費units", 11) + 2 * 5 + 4
    assert _table_widths(proc)[0] == round(expected_left)


def test_db_column_widths_cap():
    widths = db.column_widths([["項目"], ["あ" * 100]])
    assert sum(widths) == pytest.approx(300)
    small = db.column_widths([["項目"], ["短い"]])
    assert sum(small) < 300


# --- 時間指定リンク ---

def test_db_chapter_links(doc):
    body = _body(doc)
    assert f'href="https://youtu.be/{VID}?t=52">[00:52]</a>' in body
    assert f'href="https://youtu.be/{VID}?t=3723">[1:02:03]</a>' in body
    assert "長さ超え" not in body and "読めない" not in body and "秒が変" not in body


@pytest.mark.parametrize("start,expected", [
    ("00:00:52", (52, "00:52")), ("1:02:03", (3723, "1:02:03")), ("05:07", (307, "05:07")),
    ("75:30", (4530, "1:15:30")), ("x", None), ("1:75:00", None),
])
def test_db_normalize_chapter_time(start, expected):
    assert db.normalize_chapter_time(start, None) == expected


# --- 安全 ---

def test_db_escapes_input(doc):
    body = _body(doc)
    assert "<script>" not in body
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in body
    assert "&lt;script&gt;bad()&lt;/script&gt;" in body
    assert "&lt;b&gt;tag&lt;/b&gt;" in body
    assert 'href="https://example.com/a?x=1&amp;y=2"' in body


def test_db_markdown_raw_html_is_not_rendered(doc):
    body = _body(doc)
    assert "evil()" not in body or "&lt;script&gt;evil()" in body
    assert "<script" not in body


def test_db_markdown_image_is_not_img_and_only_thumbnail_candidates(doc):
    assert "<img" not in doc.html  # サムネイルは公開の段階で Docs API から入れる
    assert "https://example.com/a.png" not in re.findall(r'<img[^>]*src="([^"]+)"', doc.html)
    assert doc.thumbnail_candidates == [
        f"https://i.ytimg.com/vi/{VID}/{n}.jpg" for n in ("maxresdefault", "sddefault", "hqdefault", "mqdefault")]


def test_db_only_http_links(doc):
    body = _body(doc)
    # javascript: のリンクはリンクにならず、ただの文字として残る
    assert 'href="javascript' not in body
    assert 'href="https://example.com/ok"' in body
    for href in re.findall(r'href="([^"]+)"', body):
        assert href.startswith(("http://", "https://"))


def test_db_processing_record(doc):
    body = _body(doc)
    assert "41.2秒" in body or "41.3秒" in body
    assert "$0.0231（約3.6円、1ドル=155円で計算）" in body
    assert ">12<" in body and ">9988<" in body


def test_db_invalid_video_id_rejected():
    with pytest.raises(ValueError):
        db.build_summary_document(CAPTION, SUMMARY, RECORD, "bad\"id")


# --- 失敗ドキュメント ---

def test_db_caption_failed_has_no_summary_or_transcript():
    draft = db.build_failure_document(CAPTION, HISTORY, DocKind.CAPTION_FAILED, VID)
    body = _body(draft)
    assert "【文字起こし失敗】" in re.search(r"<h1[^>]*>(.*?)</h1>", body).group(1)
    assert "文字起こし</h2>" not in body and "こんにちは" not in body
    assert "結論" not in body and "付録" not in body
    assert "字幕が無効になっています" in body and "TRANSCRIPT_DISABLED" in body
    assert "11/28 18:31・11/28 18:47" in body
    assert ">動画情報<" in body and ">概要欄<" in body and ">タグ<" in body and ">カテゴリ<" in body


def test_db_caption_failed_without_metadata():
    body = _body(db.build_failure_document(None, HISTORY, DocKind.CAPTION_FAILED, VID))
    assert ">動画情報<" not in body
    assert "文字起こしに失敗しました" in body


def test_db_summary_failed_has_transcript_but_no_summary():
    history = [{"stage": "summary", "error_code": "OPENAI_400", "at": "2026-11-28T01:00:00+00:00"},
               {"stage": "summary", "error_code": "OPENAI_400", "at": "2026-11-28T01:05:00+00:00"}]
    body = _body(db.build_failure_document(CAPTION, history, DocKind.SUMMARY_FAILED, VID))
    assert "【要約失敗】" in body
    assert ">文字起こし<" in body and "こんにちは" in body
    assert "結論" not in body and "YouTube時間指定リンクリスト" not in body
    assert "11/28 10:00・11/28 10:05" in body
