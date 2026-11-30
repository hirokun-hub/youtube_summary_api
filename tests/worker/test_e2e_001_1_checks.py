"""設計書001-1 の e2e（E2E-02）が使う判定と、e2e の状態ファイルの守りを、手元で確かめる（外部通信なし）。"""

import json
import stat

from tests.e2e import _worker_helpers
from tests.e2e import test_e2e_001_1_02_backfill_property as e2e02

ROWS = [("job-1", "AAAAAAAAAAA", "doc-1-xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx")]
DOC = ROWS[0][2]


def test_e2e02_check_other_public_key_kept_is_not_wrong():
    # 正しい video_id に、前からあった公開の札が1つ残っている文書は、合格にする
    assert e2e02.wrong_public_video_ids(ROWS, {DOC: {"video_id": "AAAAAAAAAAA", "keep": "1"}}) == []


def test_e2e02_check_wrong_or_missing_video_id_is_wrong():
    assert e2e02.wrong_public_video_ids(ROWS, {DOC: {"video_id": "BBBBBBBBBBB"}}) == [("AAAAAAAAAAA", e2e02.mask(DOC))]
    assert e2e02.wrong_public_video_ids(ROWS, {DOC: {}}) == [("AAAAAAAAAAA", e2e02.mask(DOC))]


def _print(public_other: dict) -> dict:
    return {"name": "n", "app": {"video_id": "AAAAAAAAAAA", "job_id": "job-1"}, "public_other": public_other,
            "body": "b", "mode": {"documentMode": "PAGELESS"}, "images": "i", "image_count": 1}


def test_e2e02_check_other_public_key_kept_passes_and_lost_fails():
    before = _print({"keep": "1"})
    assert e2e02.changed_fingerprint_keys(before, _print({"keep": "1"})) == []
    assert e2e02.changed_fingerprint_keys(before, _print({})) == ["public_other"]


def test_e2e02_private_state_is_owner_only_and_deleted(tmp_path, monkeypatch):
    monkeypatch.setenv("E2E_001_1_02_STATE_DIR", str(tmp_path / "state"))
    e2e02.save_private_state({"n8n": ["x"]})
    path = e2e02.state_path()
    assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert e2e02.load_private_state() == {"n8n": ["x"]}
    e2e02.delete_private_state()
    assert not path.exists()


def test_e2e_helpers_save_state_makes_file_owner_only(tmp_path, monkeypatch):
    state_file = tmp_path / "state.json"
    state_file.write_text(json.dumps({"old": 1}))
    state_file.chmod(0o644)  # 前からある、ほかのアカウントから読めるファイル
    monkeypatch.setattr(_worker_helpers, "STATE_FILE", str(state_file))
    _worker_helpers.save_state("new", 2)
    assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
    assert json.loads(state_file.read_text()) == {"old": 1, "new": 2}
