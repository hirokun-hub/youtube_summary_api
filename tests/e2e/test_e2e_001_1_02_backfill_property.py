"""E2E-02（設計書001-1 変わること 2）：worker が前に作った文書にも公開の札が付き、n8n 時代の文書には何も書かれない。

実行環境：デプロイ後。お金はかからない。足し込み（--apply）の前と後に分けて動かす。
  1. 書く前：比べる3本（完了した文書）と n8n 時代の3本を選び、指紋を残す
       .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_001_1_02_backfill_property.py -s -k before
  2. 持ち主の許可を得て --apply（README「前に作った文書に公開の札を足す」）
  3. 書いた後：全件の札と、3本の指紋が同じこと、n8n 時代の3本に札が無いこと、もう一度動かすと書く予定が0本
       .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_001_1_02_backfill_property.py -s -k after
指紋（名前・本文・書式などのハッシュ）は worker のコンテナの中で計算し、文書の中身はコンテナの外へ出さない。
書く前の指紋と文書 ID は、自分だけが読めるフォルダ（0700）のファイル（0600）に残し、書いた後の確かめに合格したら消す。
足し込みのあとでは書く前の指紋を作り直せないので、通信の失敗などで途中で止まったときや不合格のときは残し、同じ指紋で動かし直せる。
フォルダは E2E_001_1_02_STATE_DIR（既定 ~/.cache）の下に専用の youtube_docs_worker_e2e_001_1_02 を作る。指定した場所の権限は変えない。
"""

import json
import os
import re
import stat
import subprocess
from pathlib import Path

import pytest

from tests.e2e._worker_helpers import _GOOGLE_PRELUDE, PROD_COMPOSE, exec_python, sh, worker_db_rows, write_private_json
from tests.e2e.test_e2e_001_1_01_new_document_property import FOLDER_ID, gws_search_by_property

pytestmark = pytest.mark.e2e

FOLDER_QUERY = f"'{FOLDER_ID}' in parents and mimeType = 'application/vnd.google-apps.document' and trashed = false"


def fingerprints(document_ids: list[str]) -> dict:
    """worker の鍵で読み、名前・見えない札・公開の札（video_id 以外）と、本文・ページ設定・画像の寸法のハッシュを返す。"""
    code = _GOOGLE_PRELUDE + (
        "import hashlib\n"
        "def h(v): return hashlib.sha256(json.dumps(v, ensure_ascii=False, sort_keys=True).encode()).hexdigest()\n"
        f"out = {{}}\n"
        f"for i in {document_ids!r}:\n"
        "    d = requests.get(s.google_drive_api_base_url + '/files/' + i, headers=H, timeout=30,\n"
        "        params={'fields': 'name,appProperties,properties', 'supportsAllDrives': 'true'}).json()\n"
        "    c = requests.get(s.google_docs_api_base_url + '/documents/' + i, headers=H, timeout=60).json()\n"
        "    sizes = {k: (v.get('inlineObjectProperties') or {}).get('embeddedObject', {}).get('size')\n"
        "             for k, v in (c.get('inlineObjects') or {}).items()}\n"
        "    pub = dict(d.get('properties') or {})\n"
        "    out[i] = {'name': h(d.get('name')), 'app': d.get('appProperties') or {},\n"
        "              'public_video_id': pub.pop('video_id', None), 'public_other': pub,\n"
        "              'body': h(c.get('body')), 'mode': (c.get('documentStyle') or {}).get('documentFormat'),\n"
        "              'images': h(sorted(json.dumps(v, sort_keys=True) for v in sizes.values())), 'image_count': len(sizes)}\n"
        "print(json.dumps(out, ensure_ascii=False))\n"
    )
    return json.loads(exec_python(PROD_COMPOSE, "worker", code, timeout=300))


def gws_folder_document_ids() -> list[str]:
    params = {"q": FOLDER_QUERY, "fields": "nextPageToken,incompleteSearch,files(id)", "pageSize": 1000}
    result = subprocess.run(["gws", "drive", "files", "list", "--page-all", "--page-limit", "100",
                             "--params", json.dumps(params)], capture_output=True, text=True, timeout=300)
    assert result.returncode == 0
    pages = [json.loads(line) for line in result.stdout.splitlines() if line.strip().startswith("{")]
    assert pages and not any(p.get("incompleteSearch") for p in pages) and not pages[-1].get("nextPageToken")
    return [f["id"] for p in pages for f in p.get("files") or []]


def gws_public_properties(document_id: str) -> dict:
    result = subprocess.run(["gws", "drive", "files", "get", "--params",
                             json.dumps({"fileId": document_id, "fields": "properties"})],
                            capture_output=True, text=True, timeout=60)
    assert result.returncode == 0
    return json.loads(result.stdout[result.stdout.index("{"):]).get("properties") or {}


def mask(document_id: str) -> str:
    return f"{document_id[:4]}…（{len(document_id)}桁）"


STATE_DIR_NAME = "youtube_docs_worker_e2e_001_1_02"


def state_path() -> Path:
    base = Path(os.getenv("E2E_001_1_02_STATE_DIR") or Path.home() / ".cache")
    return base / STATE_DIR_NAME / "e2e_001_1_02.json"


def _private_dir() -> Path:
    """専用のフォルダを 0700 で作る。前からあって持ち主だけのものでなければ、何も変えずに止まる。"""
    folder = state_path().parent
    folder.parent.mkdir(parents=True, exist_ok=True)  # 指定した場所（無ければ作る。前からあれば権限は変えない）
    try:
        folder.mkdir(mode=0o700)
    except FileExistsError:
        pass
    info = folder.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or stat.S_IMODE(info.st_mode) & 0o077:
        raise AssertionError(f"状態を残すフォルダ {folder} が、自分だけが使えるフォルダ（0700）ではありません")
    return folder


def save_private_state(value: dict) -> None:
    """自分だけが読めるフォルダ（0700）に、自分だけが読めるファイル（0600）で残す。"""
    _private_dir()
    write_private_json(state_path(), value)


def load_private_state() -> dict:
    with open(state_path(), encoding="utf-8") as f:
        return json.load(f)


def delete_private_state() -> None:
    state_path().unlink(missing_ok=True)


def wrong_public_video_ids(rows: list, public: dict[str, dict]) -> list[tuple[str, str]]:
    """公開の札の video_id が DB と違う文書。video_id 以外のキーは見ない（足す前と後の比べで見る）。"""
    return [(v, mask(d)) for _j, v, d in rows if public[d].get("video_id") != v]


def changed_fingerprint_keys(before: dict, after: dict) -> list[str]:
    """足す前と後で変わった項目（公開の札は video_id 以外のキーを比べる）。"""
    keys = ("name", "app", "public_other", "body", "mode", "images", "image_count")
    return [k for k in keys if after.get(k) != before.get(k)]


def test_e2e_001_1_02_before():
    # 比べる3本：仕上げまで済んだ（完了した）文書のうち、まだ公開の札が無いもの（古い順に3本）
    rows = worker_db_rows("SELECT document_id FROM jobs WHERE status = 'completed' AND layout_failed = 0 "
                          "AND document_id IS NOT NULL ORDER BY seq")
    candidates = [r[0] for r in rows]
    prints = fingerprints(candidates[:10])
    compare = [d for d in candidates[:10] if prints[d]["public_video_id"] is None][:3]
    assert len(compare) == 3, "比べる3本が見つかりません"

    # n8n 時代の3本：保存先フォルダにあり、worker の DB に無い文書
    known = {r[0] for r in worker_db_rows("SELECT document_id FROM jobs WHERE document_id IS NOT NULL")}
    n8n = [d for d in gws_folder_document_ids() if d not in known][:3]
    assert len(n8n) == 3
    for d in n8n:
        assert gws_public_properties(d) == {}, "n8n 時代の文書に、書く前から公開の札があります"

    save_private_state({"compare": {d: prints[d] for d in compare}, "n8n": n8n})
    print(f"\n[E2E-001-1-02 before] 比べる3本: {[mask(d) for d in compare]}、n8n 時代の3本: {[mask(d) for d in n8n]}")


def test_e2e_001_1_02_after():
    state = load_private_state()
    _check_after(state)
    delete_private_state()  # 合格したら、文書 ID と指紋を残さない（途中で止まったときは、動かし直せるよう残す）


def _check_after(state: dict) -> None:
    rows = worker_db_rows("SELECT job_id, video_id, document_id FROM jobs "
                          "WHERE document_id IS NOT NULL AND document_id != '' ORDER BY seq")
    assert rows

    # 全件：gws（別の OAuth クライアント）で公開の札が DB の video_id と同じで、保存先フォルダの札の検索に入っている
    found_by_video: dict[str, set[str]] = {}
    missing = []
    for _job_id, video_id, document_id in rows:
        if video_id not in found_by_video:
            found_by_video[video_id] = {f["id"] for f in gws_search_by_property(video_id)}
        if document_id not in found_by_video[video_id]:
            missing.append((video_id, mask(document_id)))
    assert missing == [], f"札で見つからない文書: {missing}"
    wrong = wrong_public_video_ids(rows, {d: gws_public_properties(d) for _j, _v, d in rows})
    assert wrong == [], f"公開の札の video_id が DB と違う文書: {wrong}"

    # 比べる3本：名前・見えない札・ほかの公開の札・本文・ページ設定・画像が足す前と同じ
    before = state["compare"]
    after = fingerprints(list(before))
    for d, b in before.items():
        a = after[d]
        assert a["public_video_id"] is not None
        assert changed_fingerprint_keys(b, a) == [], f"{mask(d)} の {changed_fingerprint_keys(b, a)} が変わりました"
        assert a["mode"] == {"documentMode": "PAGELESS"} and a["image_count"] == 1

    # n8n 時代の3本には何も書かれていない
    for d in state["n8n"]:
        assert gws_public_properties(d) == {}, f"n8n 時代の文書 {mask(d)} に公開の札があります"

    # もう一度動かすと、全部「済み」か「飛ばした」（下見で書く予定 0本）
    out = sh(f"{PROD_COMPOSE} exec -T worker python -m docs_worker.backfill_video_id_property")
    summary = out.strip().splitlines()[-1]
    match = re.fullmatch(r"合計：書いた 0 本／書く予定 0 本／済み (\d+) 本／飛ばした (\d+) 本", summary)
    assert match, summary
    assert int(match.group(2)) == 0, summary
    print(f"\n[E2E-001-1-02 after] 全 {len(rows)} 本が札で見つかった（動画 {len(found_by_video)} 本分）。2回目の下見: {summary}")
