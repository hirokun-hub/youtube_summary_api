"""E2E-03（設計書001-1 変わること 3）：README「AI がドキュメントを探す方法」の手順で、URL からその動画の文書だけにたどり着ける。

実行環境：デプロイ後。読むだけ（ドライブに書かない・お金はかからない）。
  .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_001_1_03_find_by_url.py -s
§5-2 の手順をユーザーの gws で行う小さな手順（find_document）をこのファイルに書き、本物の保存先フォルダで確かめる。
本番のフォルダに例が無いこと（失敗用の頭で始まる正常な要約）と、検索の失敗・incompleteSearch は、
gws の代わりのにせものの応答で確かめる。本文は実行ごとに作る自分だけの一時フォルダへ書き出し、終わったら消す。
"""

import json
import subprocess
import tempfile
from collections.abc import Callable
from pathlib import Path

import pytest

from docs_worker.document_builder import PREFIX_CAPTION_FAILED, PREFIX_SUMMARY_FAILED
from docs_worker.settings import DEFAULT_DRIVE_FOLDER_ID
from docs_worker.youtube_url import _VIDEO_ID_RE, extract_video_id
from tests.e2e._worker_helpers import load_state, worker_db_rows

pytestmark = pytest.mark.e2e

SCOPE = (f"'{DEFAULT_DRIVE_FOLDER_ID}' in parents and mimeType = 'application/vnd.google-apps.document'"
         " and trashed = false")
FIELDS = "nextPageToken,incompleteSearch,files(id,name,createdTime)"
FAILED_PREFIXES = (PREFIX_CAPTION_FAILED, PREFIX_SUMMARY_FAILED)
FAILED_NOTICES = ("⚠ この動画は文字起こしに失敗しました。", "⚠ この動画は要約に失敗しました。")
NOTICE_HEAD_LINES = 30  # 失敗の表示は題名の見出しと情報の行のすぐ下にある

Gws = Callable[[list[str]], tuple[int, str]]


class Unconfirmed(Exception):
    """確認できなかった（検索の失敗・incompleteSearch・最後のページまでたどれない・本文を書き出せない）。"""


class InvalidVideoId(ValueError):
    """動画 ID の形が正しくないので、探さずに止まった。"""


def real_gws(args: list[str]) -> tuple[int, str]:
    result = subprocess.run(["gws", *args], capture_output=True, text=True, timeout=300)
    return result.returncode, result.stdout


class Finder:
    """README「AI がドキュメントを探す方法」の 1〜7 を gws で行う。queries に、使った検索の条件を残す。"""

    def __init__(self, gws: Gws = real_gws, page_size: int = 100):
        self.gws = gws
        self.page_size = page_size
        self.queries: list[str] = []
        self.pages: list[int] = []  # 検索ごとのページ数

    # 1・2：動画 ID を取り出し、形を確かめる
    @staticmethod
    def video_id_of(source: str) -> str:
        if _VIDEO_ID_RE.fullmatch(source):
            return source  # 検索結果の video_id をそのまま渡したとき
        video_id = extract_video_id(source)
        if video_id is None:
            raise InvalidVideoId(source)
        return video_id

    # 3・4：範囲を絞り、最後のページまでたどる
    def list_all(self, condition: str) -> list[dict]:
        query = f"{SCOPE} and {condition}"
        self.queries.append(query)
        params = {"q": query, "fields": FIELDS, "pageSize": self.page_size}
        code, out = self.gws(["drive", "files", "list", "--page-all", "--page-limit", "100",
                              "--params", json.dumps(params)])
        if code != 0:
            raise Unconfirmed(f"検索に失敗（exit {code}）")
        try:
            pages = [json.loads(line) for line in out.splitlines() if line.strip().startswith("{")]
        except json.JSONDecodeError as exc:
            raise Unconfirmed("検索の応答が読めない") from exc
        if not pages:
            raise Unconfirmed("検索の応答が無い")
        if any(p.get("incompleteSearch") for p in pages):
            raise Unconfirmed("incompleteSearch が true")
        if pages[-1].get("nextPageToken"):
            raise Unconfirmed("最後のページまでたどれていない")
        self.pages.append(len(pages))
        # ページをまたいで同じ文書が重複して返ることがある（2026-11-30 実測：全文検索 24本が、5件ずつだと29件）
        unique: dict[str, dict] = {}
        for file in (f for p in pages for f in p.get("files") or []):
            unique.setdefault(file["id"], file)
        return list(unique.values())

    def export_text(self, document_id: str) -> str:
        """本文を自分だけの一時フォルダ（0700）へ書き出して読み、終わったら消す。"""
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "doc.txt"
            code, _out = self.gws(["drive", "files", "export", "--params",
                                   json.dumps({"fileId": document_id, "mimeType": "text/plain"}), "-o", str(path)])
            if code != 0 or not path.is_file():
                raise Unconfirmed("本文を書き出せなかった")  # 「失敗の表示が無い」と取り違えない
            return path.read_text(encoding="utf-8-sig")

    @staticmethod
    def _lines(text: str) -> list[str]:
        return [line.strip() for line in text.splitlines()]

    def is_failed(self, file: dict) -> bool:
        if not file["name"].startswith(FAILED_PREFIXES):
            return False  # 名前の頭が合わなければ本文は読まない
        head = self._lines(self.export_text(file["id"]))[:NOTICE_HEAD_LINES]
        return any(line.startswith(FAILED_NOTICES) for line in head)

    def url_video_id(self, document_id: str) -> str | None:
        """本文の「動画URL」の欄（次の空でない行）から動画 ID を読む。"""
        lines = self._lines(self.export_text(document_id))
        for i, line in enumerate(lines):
            if line == "動画URL":
                rest = [x for x in lines[i + 1:] if x]
                return extract_video_id(rest[0]) if rest else None
        return None

    # 5：失敗の文書を除き、createdTime が一番新しい1本
    def choose(self, files: list[dict]) -> dict:
        for file in sorted(files, key=lambda f: f["createdTime"], reverse=True):
            if not self.is_failed(file):
                return {"result": "found", "file": file}
        return {"result": "failed_only"}

    def find(self, source: str) -> dict:
        video_id = self.video_id_of(source)
        tagged = self.list_all(f"properties has {{ key='video_id' and value='{video_id}' }}")
        if tagged:
            return {**self.choose(tagged), "via": "property", "video_id": video_id}
        # 6：札で0件なら全文検索し、「動画URL」の欄が同じ ID のものだけを残す
        hits = self.list_all(f"fullText contains '{video_id}'")
        matched = [f for f in hits if self.url_video_id(f["id"]) == video_id]
        if matched:
            return {**self.choose(matched), "via": "fulltext", "video_id": video_id, "fulltext_hits": len(hits)}
        # 7：それでも無い
        return {"result": "none", "video_id": video_id, "fulltext_hits": len(hits)}


def mask(document_id: str) -> str:
    return f"{document_id[:4]}…（{len(document_id)}桁）"


def latest_worker_document(video_id: str) -> str:
    """worker の DB で、その動画の一番新しく作った文書（失敗で確定を除く）。"""
    rows = worker_db_rows(f"SELECT document_id FROM jobs WHERE video_id = '{video_id}' AND status = 'completed' "
                          "AND document_id IS NOT NULL AND document_id != '' ORDER BY seq DESC LIMIT 1")
    assert rows, video_id
    return rows[0][0]


def assert_scoped(finder: Finder) -> None:
    """どの検索も、保存先フォルダ・種類・ゴミ箱除外の条件で始まっている（変わること 3 の 5）。"""
    assert finder.queries
    for query in finder.queries:
        assert query.startswith(SCOPE + " and "), query


# ---- 本物の保存先フォルダで ----

def test_e2e_001_1_03_worker_document_by_url_and_video_id():
    """1・3・4：worker の文書は札で見つかる。URL の2つの形と、検索結果の video_id で同じ1本。題名が「【」の正常な要約も選ばれる。"""
    video_id = "HAQzAaeThbE"  # 札で2本（2026-11-28・11-30 作成）。題名が「【Pythonプログラミング入門】…」
    assert load_state("e2e_001_1_01_job_id")  # E2E-01 で作った新しいほうの文書があること
    expected = latest_worker_document(video_id)
    found_ids = set()
    for source in (f"https://youtu.be/{video_id}", f"https://www.youtube.com/watch?v={video_id}", video_id):
        finder = Finder()
        result = finder.find(source)
        assert result["result"] == "found" and result["via"] == "property", result
        assert result["file"]["name"].startswith("【") and not result["file"]["name"].startswith(FAILED_PREFIXES)
        assert len(finder.queries) == 1  # 札で見つかったので全文検索はしない
        assert_scoped(finder)
        found_ids.add(result["file"]["id"])
    assert found_ids == {expected}, [mask(d) for d in found_ids]
    print(f"\n[E2E-001-1-03] worker の文書: {video_id} → {mask(expected)}（URL 2形・video_id で同じ）")


def test_e2e_001_1_03_n8n_document_by_fulltext():
    """2：n8n 時代の文書は札で0件、全文検索と「動画URL」の欄の照らし合わせで1本だけ残る。"""
    finder = Finder()
    result = finder.find("https://www.youtube.com/watch?v=R0pr3_ArRQM")
    assert result["result"] == "found" and result["via"] == "fulltext", result
    assert result["fulltext_hits"] == 1
    assert_scoped(finder)
    print(f"\n[E2E-001-1-03] n8n 時代の文書: R0pr3_ArRQM → {mask(result['file']['id'])}")


def test_e2e_001_1_03_description_mention_is_excluded():
    """2：概要欄でその動画を紹介しているだけの文書は除かれ、「まだ無い」になる（R0pr3_ArRQM の文書の概要欄に IYfc9RR6RZg）。"""
    finder = Finder()
    result = finder.find("https://youtu.be/IYfc9RR6RZg")
    assert result["fulltext_hits"] >= 1, result  # 全文検索には当たる
    assert result["result"] == "none", result
    assert_scoped(finder)


def test_e2e_001_1_03_real_failed_document_is_excluded():
    """4：本当の失敗の文書（名前の頭と本文の失敗の表示の両方がある）は除かれ、失敗で終わったと分かる。"""
    rows = worker_db_rows("SELECT video_id FROM jobs WHERE status = 'failed' AND document_id IS NOT NULL")
    assert rows
    video_id = rows[0][0]
    result = Finder().find(video_id)
    assert result["result"] == "failed_only" and result["via"] == "property", result
    print(f"\n[E2E-001-1-03] 失敗の文書: {video_id} → 失敗で終わった")


def test_e2e_001_1_03_follows_every_page():
    """6：当たりが1ページに収まらない検索でも、最後のページまでたどる（XvdJz2o-l60 は全文検索で24件ほど）。"""
    condition = "fullText contains 'XvdJz2o-l60'"
    whole = Finder().list_all(condition)
    small = Finder(page_size=5)
    paged = small.list_all(condition)
    assert len(whole) > 5 and small.pages[0] > 1
    # 重複を除けば、ページの大きさにかかわらず同じ文書の組になる
    assert sorted(f["id"] for f in paged) == sorted(f["id"] for f in whole)
    # 札の検索も、1ページ1件にして最後までたどれば同じ1本を選ぶ
    one = Finder(page_size=1)
    result = one.find("XvdJz2o-l60")
    assert one.pages[0] > 1
    assert result["result"] == "found" and result["file"]["id"] == latest_worker_document("XvdJz2o-l60")
    print(f"\n[E2E-001-1-03] 全文検索 {len(whole)} 件を {small.pages[0]} ページでたどった")


def test_e2e_001_1_03_invalid_id_stops_before_search():
    """7：形の正しくない値は、検索を1回もせずに止まる。"""
    calls = []
    finder = Finder(gws=lambda args: calls.append(args) or (0, ""))
    for source in ("abc'def", "abc'defghij", "https://www.youtube.com/watch?v=abc'defghij", "https://example.com/watch?v=dQw4w9WgXcQ"):
        with pytest.raises(InvalidVideoId):
            finder.find(source)
    assert calls == []


# ---- にせものの gws で（本番のフォルダに例が無い場合・失敗の場合） ----

class FakeGws:
    """検索の条件ごとの応答（ページのリスト）と、文書ごとの本文を返す。"""

    def __init__(self, searches: dict[str, list[dict]], texts: dict[str, str], list_code: int = 0,
                 export_code: int = 0):
        self.searches, self.texts = searches, texts
        self.list_code, self.export_code = list_code, export_code
        self.exported: list[str] = []

    def __call__(self, args: list[str]) -> tuple[int, str]:
        params = json.loads(args[args.index("--params") + 1])
        if args[:3] == ["drive", "files", "list"]:
            for key, pages in self.searches.items():
                if key in params["q"]:
                    return self.list_code, "\n".join(json.dumps(p) for p in pages)
            return self.list_code, json.dumps({"files": [], "incompleteSearch": False})
        self.exported.append(params["fileId"])
        if self.export_code == 0:
            Path(args[args.index("-o") + 1]).write_text(self.texts[params["fileId"]], encoding="utf-8")
        return self.export_code, ""


def _doc(doc_id: str, name: str, created: str) -> dict:
    return {"id": doc_id, "name": name, "createdTime": created}


def _body(title: str, notice: str | None, video_id: str = "dQw4w9WgXcQ") -> str:
    lines = [f"﻿{title}", "チャンネル ｜ 2026-11-30 ｜ 4:00"]
    if notice:
        lines.append(notice + "要約はありません。")
    lines += ["要約", "本文", "動画情報", "\t動画URL", f"\thttps://www.youtube.com/watch?v={video_id}"]
    return "\r\n".join(lines)


TAG = "properties has { key='video_id' and value='dQw4w9WgXcQ' }"


def test_e2e_001_1_03_fake_failed_prefix_title_is_normal_summary():
    """4：題名が「【要約失敗】の対処法」の正常な要約は選ばれ、より新しい本当の失敗の文書は除かれる。"""
    normal = _doc("normal-1", "【要約失敗】の対処法 ｜ ch ｜ 2026-11-01", "2026-11-28T00:00:00Z")
    failed = _doc("failed-1", "【要約失敗】【要約失敗】の対処法 ｜ ch ｜ 2026-11-01", "2026-11-30T00:00:00Z")
    gws = FakeGws({TAG: [{"files": [normal, failed], "incompleteSearch": False}]},
                  {"normal-1": _body("【要約失敗】の対処法", None), "failed-1": _body("【要約失敗】の対処法", FAILED_NOTICES[1])})
    result = Finder(gws=gws).find("dQw4w9WgXcQ")
    assert result["result"] == "found" and result["file"]["id"] == "normal-1"
    assert gws.exported == ["failed-1", "normal-1"]  # 名前の頭が合ったものだけ本文を読む


def test_e2e_001_1_03_fake_bracket_title_reads_no_body():
    """4：「【解説】…」のような名前は、本文を読まずに正常な要約として選ぶ。"""
    gws = FakeGws({TAG: [{"files": [_doc("a", "【解説】何か ｜ ch ｜ 2026-11-01", "2026-11-30T00:00:00Z")]}]}, {})
    assert Finder(gws=gws).find("dQw4w9WgXcQ")["file"]["id"] == "a"
    assert gws.exported == []


@pytest.mark.parametrize("pages,code", [
    ([{"files": [], "incompleteSearch": True}], 0),                                     # 不完全な検索
    ([{"files": [], "nextPageToken": "next"}], 0),                                      # 最後のページまでたどれない
    ([], 0),                                                                            # 応答が無い
    ([{"files": []}], 1),                                                               # 検索が途中で失敗
])
def test_e2e_001_1_03_fake_unconfirmed_is_not_none(pages, code):
    """6：札の検索が不完全・失敗のときは「確認できなかった」になり、全文検索へ進んで「無い」を決めない。"""
    gws = FakeGws({TAG: pages}, {}, list_code=code)
    finder = Finder(gws=gws)
    with pytest.raises(Unconfirmed):
        finder.find("https://youtu.be/dQw4w9WgXcQ")
    assert len(finder.queries) == 1


def test_e2e_001_1_03_fake_fulltext_incomplete_is_unconfirmed():
    """6：全文検索のどこかのページが incompleteSearch なら「確認できなかった」。"""
    gws = FakeGws({"fullText": [{"files": [], "nextPageToken": "p2"}, {"files": [], "incompleteSearch": True}]}, {})
    with pytest.raises(Unconfirmed):
        Finder(gws=gws).find("dQw4w9WgXcQ")


def test_e2e_001_1_03_fake_export_failure_is_unconfirmed():
    """本文を書き出せないときは「失敗の表示が無い」と取り違えず、「確認できなかった」になる。"""
    failed = _doc("f", "【文字起こし失敗】x ｜ ch ｜ 2026-11-01", "2026-11-30T00:00:00Z")
    gws = FakeGws({TAG: [{"files": [failed]}]}, {}, export_code=1)
    with pytest.raises(Unconfirmed):
        Finder(gws=gws).find("dQw4w9WgXcQ")
