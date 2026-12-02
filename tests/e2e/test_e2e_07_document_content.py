"""E2E-07：ドキュメントの中身と見た目（設計書001 変わること 7）。

実行環境：デプロイ後。E2E-04 で作ったドキュメントを、worker と同じ OAuth クライアントとリフレッシュトークンで読む
（appProperties は作ったアプリからしか見えないため。読み取りは worker のコンテナの中で行い、秘密は外へ出さない）。お金はかからない。
  .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_07_document_content.py -s
見た目の最終判断は主観なので、1本のリンクをユーザーに見てもらう（0-1 の 4）。
後片付け（ゴミ箱へ移す）は、ユーザーの確認が済んでから `trash_documents` で行う。
"""

import re

import pytest

from tests.e2e._worker_helpers import document_id_from_url, get_jobs, google_documents, load_state

pytestmark = pytest.mark.e2e

EXPECTED_ORDER = ["付録：動画・チャンネル情報", "YouTube時間指定リンクリスト", "動画情報", "概要欄", "タグ", "カテゴリ",
                  "処理の記録", "文字起こし"]


def _text(paragraph: dict) -> str:
    return "".join(e.get("textRun", {}).get("content", "") for e in paragraph.get("elements", []))


def _paragraphs(doc: dict):
    for element in doc["body"]["content"]:
        if "paragraph" in element:
            yield element["paragraph"]


def _all_text_runs(doc: dict) -> list[dict]:
    """見出し・本文・表の中の、空白でない文字の並び（textRun）をすべて返す。"""
    runs = []

    def walk(content):
        for element in content:
            for item in (element.get("paragraph") or {}).get("elements", []):
                run = item.get("textRun")
                if run and run.get("content", "").strip():
                    runs.append(run)
            for row in (element.get("table") or {}).get("tableRows", []):
                for cell in row.get("tableCells", []):
                    walk(cell.get("content", []))

    walk(doc["body"]["content"])
    return runs


def _table_cells(table: dict) -> list[list[str]]:
    rows = []
    for row in table["tableRows"]:
        cells = []
        for cell in row["tableCells"]:
            cells.append("".join(_text(c["paragraph"]) for c in cell["content"] if "paragraph" in c).strip())
        rows.append(cells)
    return rows


def _check_document(job: dict, info: dict) -> list[str]:
    doc, drive = info["docs"], info["drive"]
    video_id, job_id = job["video_id"], job["job_id"]
    printed = []

    # 名前「タイトル ｜ チャンネル ｜ 投稿日」
    assert re.fullmatch(r".+ ｜ .+ ｜ \d{4}-\d{2}-\d{2}", drive["name"]), drive["name"]
    # appProperties
    assert drive["appProperties"] == {"video_id": video_id, "job_id": job_id}
    # PAGELESS
    assert doc["documentStyle"]["documentFormat"]["documentMode"] == "PAGELESS"

    paragraphs = list(_paragraphs(doc))
    # 先頭がサムネイル画像
    first = paragraphs[0]
    assert any("inlineObjectElement" in e for e in first["elements"]), "先頭がサムネイル画像ではありません"
    assert len(doc.get("inlineObjects", {})) == 1

    # 見出しの順と太字
    named_bold = {s["namedStyleType"]: bool(s.get("textStyle", {}).get("bold"))
                  for s in doc.get("namedStyles", {}).get("styles", [])}
    headings = []
    for p in paragraphs:
        style = p.get("paragraphStyle", {}).get("namedStyleType", "")
        if style.startswith("HEADING") or style == "TITLE":
            text = _text(p).strip()
            headings.append(text)
            runs = [e["textRun"] for e in p["elements"] if "textRun" in e and e["textRun"]["content"].strip()]
            # 文字の印（bold）が無いときは、段落の型（namedStyles）の太字を受け継ぐ。Docs は同じ HTML でも、
            # 見出しの太字を文字の印で持つ本と、段落の型だけで持つ本がある（2026-11-29 実測）
            inherited = named_bold.get(style, False)
            assert all(r.get("textStyle", {}).get("bold", inherited) for r in runs), f"見出しが太字ではありません: {text}"
    # 要約の本文が空でない：題名（見出し1）の下の1行より後ろから「付録」の見出しまでに、空白でない段落が1つ以上ある
    title_at = next(n for n, p in enumerate(paragraphs) if p.get("paragraphStyle", {}).get("namedStyleType") == "HEADING_1")
    appendix_at = next(n for n, p in enumerate(paragraphs) if _text(p).strip() == "付録：動画・チャンネル情報")
    summary_texts = [_text(p).strip() for p in paragraphs[title_at + 2:appendix_at]
                     if p.get("paragraphStyle", {}).get("namedStyleType", "NORMAL_TEXT") == "NORMAL_TEXT" and _text(p).strip()]
    assert summary_texts, "要約の本文がありません"
    printed.append(f"要約の本文の段落: {len(summary_texts)}")
    positions = [headings.index(h) for h in EXPECTED_ORDER]
    assert positions == sorted(positions), headings
    assert headings[-1] == "文字起こし"
    printed.append(f"見出し: {headings}")

    # 本文（横線の前）13pt・行間 150%（コードの囲みは 140%）、付録（横線の後ろ）12pt・行間 150%。字体はすべて Noto Sans JP
    # （2026-11-29 ユーザー確定のシンプル版。題名の下の「チャンネル ・ 投稿日 ・ 長さ」の1行は 12pt のグレー）
    rule_at = [n for n, p in enumerate(paragraphs) if any("horizontalRule" in e for e in p["elements"])]
    assert len(rule_at) == 1, "要約の本文と付録の境目の横線が1本ではありません"
    main_runs, muted_runs = [], []
    for n, p in enumerate(paragraphs):
        if p.get("paragraphStyle", {}).get("namedStyleType", "NORMAL_TEXT") != "NORMAL_TEXT" or not _text(p).strip():
            continue
        runs = [e["textRun"] for e in p["elements"] if "textRun" in e and e["textRun"]["content"].strip()]
        spacing = round(p["paragraphStyle"].get("lineSpacing", 0))
        if n < rule_at[0]:
            assert spacing in (150, 140), p["paragraphStyle"]
            main_runs += runs
        else:
            assert spacing == 150, p["paragraphStyle"]
            muted_runs += runs
    assert main_runs and muted_runs
    main_sizes = {r.get("textStyle", {}).get("fontSize", {}).get("magnitude") for r in main_runs}
    muted_sizes = {r.get("textStyle", {}).get("fontSize", {}).get("magnitude") for r in muted_runs}
    assert main_sizes <= {13, 12} and 13 in main_sizes, main_sizes  # 12 は題名の下の1行だけ
    assert sum(r.get("textStyle", {}).get("fontSize", {}).get("magnitude") == 12 for r in main_runs) <= 1
    assert muted_sizes == {12}, muted_sizes
    # 字体は、見出し・本文・表の中のすべての空白でない文字が Noto Sans JP（Drive の変換が落とすことがあるため。仕上げで戻す）
    fonts = {r.get("textStyle", {}).get("weightedFontFamily", {}).get("fontFamily") for r in _all_text_runs(doc)}
    assert fonts == {"Noto Sans JP"}, fonts
    printed.append(f"本文 {sorted(main_sizes)}pt・付録 {sorted(muted_sizes)}pt・字体 {fonts}")

    # 表の列幅（合計 300pt 以下。§5-4 のとおり列ごとの上限は無い）と見た目（薄いグレーの線・見出しの行の背景）と処理の記録
    tables = [e["table"] for e in doc["body"]["content"] if "table" in e]
    assert tables
    for table in tables:
        columns = table.get("tableStyle", {}).get("tableColumnProperties", [])
        widths = [c.get("width", {}).get("magnitude") for c in columns]
        # 上限は 300pt（2026-11-29 に 468pt から変更。iPhone の画面に収まる幅）。四捨五入の分だけ余裕
        # 上限は 300pt（2026-11-29 に 468pt から変更。iPhone の画面に収まる幅）。出力は切り捨ての整数
        assert None not in widths and sum(widths) <= 300, widths
        header_cells = table["tableRows"][0]["tableCells"]
        for cell in header_cells:
            style = cell["tableCellStyle"]
            assert style.get("backgroundColor", {}).get("color"), "見出しの行に背景がありません"
            assert style["borderTop"]["width"]["magnitude"] == 0.75, style["borderTop"]
            # 見出しの行に空の1行が混ざっていない
            text = "".join(e.get("textRun", {}).get("content", "") for p in cell["content"]
                           for e in p.get("paragraph", {}).get("elements", []))
            assert text.count("\n") == 1, repr(text)
    record = dict(r[:2] for r in _table_cells(tables[-1]) if len(r) >= 2)
    assert re.fullmatch(r"\d+\.\d秒", record["要約にかかった時間"]), record
    assert re.search(r"約\d+\.\d円", record["要約の費用"]), record
    printed.append(f"処理の記録: 時間={record['要約にかかった時間']} 費用={record['要約の費用']}")

    # 時間指定リンクの URL の形
    links = [e["textRun"]["textStyle"]["link"]["url"] for p in paragraphs for e in p["elements"]
             if e.get("textRun", {}).get("textStyle", {}).get("link", {}).get("url")]
    time_links = [u for u in links if "?t=" in u]
    assert time_links, links
    assert all(re.fullmatch(rf"https://youtu\.be/{re.escape(video_id)}\?t=\d+", u) for u in time_links), time_links
    return printed


def test_e2e_07_document_content_and_layout():
    job_ids = load_state("e2e04_job_ids")
    jobs = {j["job_id"]: j for j in get_jobs(job_ids)["jobs"]}
    doc_ids = {j: document_id_from_url(jobs[j]["document_url"]) for j in job_ids}
    docs = google_documents(list(doc_ids.values()))
    for job_id, doc_id in doc_ids.items():
        info = docs[doc_id]
        assert info["drive_status"] == 200 and info["docs_status"] == 200
        for line in _check_document(jobs[job_id], info):
            print(f"\n[E2E-07] {doc_id[:6]}…: {line}")
    print(f"\n[E2E-07] ユーザーに見てもらう1本: {jobs[job_ids[0]]['document_url']}")
