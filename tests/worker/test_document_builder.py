"""設計書001 step 5-1: document_builder（名前・並び・見た目の数値・列幅・時間リンク・安全）。"""

import math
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
    order = ["<h1", "テストch ・ 2026-11-20 ・ 1:02:05", "結論", "付録：動画・チャンネル情報",
             "YouTube時間指定リンクリスト", ">動画情報<", ">概要欄<", ">タグ<", ">カテゴリ<", ">処理の記録<", ">文字起こし<"]
    positions = [body.index(marker) for marker in order]
    assert positions == sorted(positions)


# --- §5-4 の数値 ---

def _main_and_muted(body: str) -> tuple[str, str]:
    main, _, muted = body.partition(db.SECTION_RULE)
    assert muted, "要約の本文と付録の境目の横線がありません"
    return main, muted


HEAD_LINE_P = ("<p style=\"font-size:13pt;line-height:1.5;margin:0 0 6pt 0;color:#1f2328;font-family:'Noto Sans JP';"
               "font-size:12pt;color:#57606a;\">")


def test_db_style_numbers(doc):
    """§5-4（2026-11-29 ユーザー確定のシンプル版）：本文 12pt・行間 1.5・墨色、表 11pt・行間 1.15、見出しは太字と余白。"""
    body = _body(doc)
    main, muted = _main_and_muted(body)
    paragraphs = [p for p in re.findall(r"<p[ >][^>]*>", main.replace(db.TABLE_SPACER, "")) if p != HEAD_LINE_P]
    assert paragraphs
    for p in paragraphs:
        assert "font-size:13pt;line-height:1.5;margin:0 0 6pt 0;color:#1f2328;font-family:'Noto Sans JP';" in p
    for li in re.findall(r"<li[ >][^>]*>", main):
        assert "font-size:13pt;line-height:1.5;" in li
    for cell in re.findall(r"<t[dh][ >][^>]*>", body):
        assert "font-size:12pt;line-height:1.15;" in cell and "font-family:'Noto Sans JP';" in cell
    for th in re.findall(r"<th[ >][^>]*>", body):
        assert "font-weight:bold" in th
    assert re.search(r"<h1 style=\"font-size:22pt;margin:12pt 0 12pt 0;color:#111827;font-family:'Noto Sans JP';"
                     r"font-weight:bold;\"", body)
    assert re.search(r"<h2 style=\"font-size:17pt;margin:18pt 0 10pt 0;[^\"]*font-weight:bold;\"", body)
    assert re.search(r"<h3 style=\"font-size:14pt;margin:18pt 0 10pt 0;[^\"]*font-weight:bold;\"", body)
    assert "<strong>" not in body and "<b>" not in body
    assert "<span style=\"font-weight:bold;font-family:'Noto Sans JP';\">大事な点</span>" in body


def test_db_head_line_is_one_muted_line(doc):
    """チャンネル・投稿日・長さは、題名の下のグレーの1行にまとめる。"""
    body = _body(doc)
    assert HEAD_LINE_P + "テストch ・ 2026-11-20 ・ 1:02:05</p>" in body
    assert "チャンネル</span>：" not in body.split("<h2", 1)[0]


def test_db_appendix_is_muted_after_rule(doc):
    """付録（動画情報〜文字起こし）は横線の後ろで、本文 11pt・グレー。要約の本文と時間指定リンクは横線の前。"""
    main, muted = _main_and_muted(_body(doc))
    assert "結論" in main and "YouTube時間指定リンクリスト" in main
    for name in ("動画情報", "概要欄", "タグ", "カテゴリ", "処理の記録", "文字起こし"):
        assert f">{name}<" in muted and f">{name}<" not in main
    for p in re.findall(r"<p[ >][^>]*>", muted.replace(db.TABLE_SPACER, "")):
        assert "font-size:12pt;line-height:1.5;margin:0 0 6pt 0;color:#57606a;" in p


def test_db_section_rule_is_its_own_paragraph(doc):
    """横線は専用の小さな段落の中に置く（Drive が見出しの中に入れると、横線と見出しがくっつく。2026-11-29 実測）。"""
    body = _body(doc)
    assert body.count("<hr>") == 1
    assert "<hr><p style=" in body


def test_db_failure_document_appendix_is_muted():
    draft = db.build_failure_document(CAPTION, HISTORY, DocKind.CAPTION_FAILED, VID)
    main, muted = _main_and_muted(_body(draft))
    assert ">動画情報<" in muted and "【文字起こし失敗】" in main


@pytest.mark.parametrize("markdown,expected", [
    ("話し手は、**書きやすく、読みやすい「f文字列」**を使う。", "<strong>書きやすく、読みやすい「f文字列」</strong>を使う"),
    ("**普通の太字**です。", "<strong>普通の太字</strong>です"),
])
def test_db_cjk_bold_is_rendered(markdown, expected):
    """日本語の文の中で CommonMark が太字にしない **…**（閉じの前が記号・後ろが文字）も太字にする（2026-11-29 実測）。"""
    assert expected in db.render_markdown(markdown)


def test_db_cjk_bold_fix_does_not_touch_code():
    html_out = db.render_markdown("`**x**` と\n\n```\n**y**\n```")
    assert "<code>**x**</code>" in html_out and "**y**" in html_out and "<strong>" not in html_out


def test_db_code_block_and_inline_code_use_body_style():
    """AI の要約にコードの囲み（```）や `コード` があっても、本文と同じ字体にする（§5-4。E2E-07 で Courier・行間なしを実測）。
    コードの囲みは、字下げと少し落とした色で本文と見分ける（背景色は Drive の変換で消える）。"""
    summary = dict(SUMMARY, summary_markdown="## 例\n\n```python\nx = '山田'\nprint(x)\n```\n\n本文の `x` です。")
    body = _body(db.build_summary_document(CAPTION, summary, RECORD, VID))
    pres = re.findall(r"<pre[ >][^>]*>", body)
    assert pres
    for pre in pres:
        assert ("font-size:13pt;line-height:1.4;margin:0 0 6pt 0;margin-left:14pt;color:#3b4452;"
                "font-family:'Noto Sans JP';") in pre
    codes = re.findall(r"<code[ >][^>]*>", body)
    assert len(codes) == 2
    for code in codes:
        assert "font-family:'Noto Sans JP';" in code
    assert "x = &#x27;山田&#x27;" in body or "x = &#39;山田&#39;" in body or "x = '山田'" in body


def test_db_column_widths_keeps_short_columns_and_shrinks_long_one():
    """合計が 300pt を超えるときは長い列だけを縮め、短い数字の列は縮めない（2026-11-29 実測：「000000012 / 3」と折り返した）。"""
    columns = [["目的", "先頭をゼロで埋め、全体を10文字にする"], ["書き方の例", "f'{123:010}'"], ["表示結果", "0000000123"]]
    natural = [max(db.text_width_pt(c, 12) for c in col) + 2 * 7 + 4 for col in columns]
    widths = db.column_widths(columns)
    assert 300 - len(widths) < sum(widths) <= 300  # 出力は切り捨ての整数
    assert widths[1] == math.floor(natural[1]) and widths[2] == math.floor(natural[2])
    assert widths[0] < natural[0]


def test_db_text_width_narrow_chars():
    """細い記号（' { } , : など）は普通の半角より狭く見積もる（PDF で実測して合わせた）。"""
    assert db.text_width_pt("'{},", 10) < db.text_width_pt("abcd", 10) < db.text_width_pt("ああああ", 10)


def test_db_table_look_borders_header_background_and_spacing(doc):
    """表の見た目（§5-4。2026-11-29 ユーザーが見本 B で確定）：薄いグレーの線・見出しの行の背景・表の後の余白。"""
    body = _body(doc)
    for cell in re.findall(r"<t[dh][ >][^>]*>", body):
        assert "border:0.75pt solid #d0d5dd;" in cell
    for th in re.findall(r"<th[ >][^>]*>", body):
        assert "background-color:#eef1f5;" in th
    for td in re.findall(r"<td[ >][^>]*>", body):
        assert "background-color" not in td
    assert body.count("</table>") == body.count("</table>" + db.TABLE_SPACER)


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
        assert sum(widths) <= 300  # iPhone の画面に収まる幅。出力は切り捨ての整数なので余裕は要らない
        # 上を下より 2pt 多く（Drive の余白の重なりを PDF で測ってそろえた値）
        assert "padding:4pt 7pt 2pt 7pt;" in table
    # 左の列は項目名の一番長い幅に合わせる（「字幕API 本日消費units」）
    proc = tables[2]
    expected_left = db.text_width_pt("字幕API 本日消費units", 12) + 2 * 7 + 4
    assert _table_widths(proc)[0] == math.floor(expected_left)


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


# --- 2026-11-29 再レビュー（youtube:2・d1f9d15）---

def test_db_cjk_bold_fix_does_not_touch_link_url():
    """太字の補正は本文の文字だけに効かせる。リンク先の URL の中の ** は変えない。"""
    html_out = db.render_markdown("[リンク](https://example.com/a**b**c) を見る")
    assert 'href="https://example.com/a**b**c"' in html_out
    assert "<strong>" not in html_out


def test_db_table_whitespace_removal_keeps_space_between_inline_tags():
    """表の改行の除去は、行・セルなどの構造のタグの間だけ。別々に太字にした New と York の間の空白は1つ残す。"""
    html_out = db.render_markdown("| 都市 |\n|---|\n| **New** **York** |")
    assert "<strong>New</strong> <strong>York</strong>" in html_out
    table = re.search(r"<table>.*?</table>", html_out, re.S).group(0)
    assert not re.search(r"</?(?:table|thead|tbody|tr|th|td)\b[^>]*>\s+<", table)


def test_db_column_widths_rounded_total_within_cap_for_eight_columns():
    """同じ幅の8列でも、出力する整数の幅の合計が 300pt を超えない（丸めで 38×8=304 にならない）。"""
    widths = db.column_widths([["あああ"]] * 8)
    assert all(isinstance(w, int) for w in widths)
    assert sum(widths) <= 300
    body = db.render_markdown("|" + "|".join(["あああ"] * 8) + "|\n|" + "|".join(["---"] * 8) + "|\n|" + "|".join(["い"] * 8) + "|")
    assert sum(int(w) for w in re.findall(r"width:(\d+)pt", re.search(r"<tr>.*?</tr>", body, re.S).group(0))) <= 300


def test_db_column_widths_long_left_label_follows_content():
    """左に長い項目名がある2列は、§5-4 のとおり中身に合わせる（左の列だけの上限は無い）。合計は 300pt 以下。"""
    widths = db.column_widths([["項目", "とても長い項目名のとても長い項目名"], ["値", "1"]])
    assert widths[0] > widths[1]
    assert sum(widths) <= 300
