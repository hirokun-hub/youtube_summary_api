"""設計書001-1 step 2-2: 前に作った文書へ公開の札を足す手順（図2）。Drive はにせもの。"""

import pytest

from docs_worker import backfill_video_id_property as backfill
from docs_worker.google_docs_publisher import GoogleError
from docs_worker.job_store import TaggableDocument
from docs_worker.models import DocumentTags

JOB_A = "aaaaaaaa-1111-4111-8111-111111111111"
JOB_B = "bbbbbbbb-2222-4222-8222-222222222222"
JOB_C = "cccccccc-3333-4333-8333-333333333333"
VID_A = "videoAAAAA1"
VID_B = "videoBBBBB2"
VID_C = "videoCCCCC3"
DOC_A = "1AaaaDocumentIdAaaaaaaaaaaaaaaaaaaaaaaaaaaa"
DOC_B = "1BbbbDocumentIdBbbbbbbbbbbbbbbbbbbbbbbbbbbb"
DOC_C = "1CcccDocumentIdCcccccccccccccccccccccccccccc"


class FakeStore:
    def __init__(self, rows):
        self.rows = rows

    def documents_to_tag(self):
        return list(self.rows)


class FakeDrive:
    """文書ごとの札を持ち、足す要求を記録する。clobber を指定すると、足したときに札を置き換える。"""

    def __init__(self, tags: dict[str, DocumentTags], read_errors=None, write_errors=None, clobber=None,
                 drop_write=False, errors_after_write=None):
        self.tags = {k: DocumentTags(dict(v.private), dict(v.public)) for k, v in tags.items()}
        self.read_errors = dict(read_errors or {})
        self.write_errors = dict(write_errors or {})
        self.clobber = clobber  # 足したあとの札を作る関数（Drive が札を置き換えた場合のにせもの）
        self.drop_write = drop_write  # 足したと言いながら付かない場合のにせもの
        self.errors_after_write = dict(errors_after_write or {})  # 書けたのに誤り（通信断・5xx）を返すにせもの
        self.reads = []
        self.writes = []

    def read_tags(self, document_id):
        self.reads.append(document_id)
        if document_id in self.read_errors:
            raise self.read_errors[document_id]
        tag = self.tags[document_id]
        return DocumentTags(dict(tag.private), dict(tag.public))

    def add_public_video_id(self, document_id, video_id):
        self.writes.append((document_id, video_id))
        if document_id in self.write_errors:
            raise self.write_errors[document_id]
        if self.drop_write:
            return
        before = self.tags[document_id]
        if self.clobber:
            self.tags[document_id] = self.clobber(before, video_id)
        else:
            self.tags[document_id] = DocumentTags(dict(before.private), {**before.public, "video_id": video_id})
        if document_id in self.errors_after_write:
            raise self.errors_after_write[document_id]


def row(job_id, video_id, doc):
    return TaggableDocument(job_id=job_id, video_id=video_id, document_id=doc)


def private(job_id, video_id, **extra):
    return {"video_id": video_id, "job_id": job_id, **extra}


ROWS = [row(JOB_A, VID_A, DOC_A), row(JOB_B, VID_B, DOC_B), row(JOB_C, VID_C, DOC_C)]


def fresh_tags():
    return {
        DOC_A: DocumentTags(private(JOB_A, VID_A), {}),
        DOC_B: DocumentTags(private(JOB_B, VID_B, extra="keep"), {"other": "1"}),
        DOC_C: DocumentTags(private(JOB_C, VID_C), {}),
    }


def run(rows, drive, apply):
    lines = []
    report = backfill.run_backfill(FakeStore(rows), drive, apply=apply, out=lines.append)
    return report, lines


# --- 下見 ---

def test_bf_dry_run_never_writes():
    drive = FakeDrive(fresh_tags())
    report, lines = run(ROWS, drive, apply=False)
    assert drive.writes == []
    assert report.counts == {"written": 0, "planned": 3, "done": 0, "skipped": 0}
    assert not report.stopped
    assert sum(line.startswith("書く予定：") for line in lines) == 3


# --- 書く ---

def test_bf_apply_writes_and_rereads():
    drive = FakeDrive(fresh_tags())
    report, lines = run(ROWS, drive, apply=True)
    assert drive.writes == [(DOC_A, VID_A), (DOC_B, VID_B), (DOC_C, VID_C)]
    assert report.counts == {"written": 3, "planned": 0, "done": 0, "skipped": 0}
    # 書いたあとに読み直している（1本につき、書く前と後の2回）
    assert drive.reads == [DOC_A, DOC_A, DOC_B, DOC_B, DOC_C, DOC_C]
    # 見えない札とほかの公開の札は残る
    assert drive.tags[DOC_B] == DocumentTags(private(JOB_B, VID_B, extra="keep"), {"other": "1", "video_id": VID_B})


def test_bf_already_tagged_is_done():
    tags = fresh_tags()
    tags[DOC_A] = DocumentTags(private(JOB_A, VID_A), {"video_id": VID_A})
    drive = FakeDrive(tags)
    report, lines = run(ROWS, drive, apply=True)
    assert (DOC_A, VID_A) not in drive.writes
    assert report.counts["done"] == 1 and report.counts["written"] == 2


def test_bf_second_run_is_all_done():
    drive = FakeDrive(fresh_tags())
    run(ROWS, drive, apply=True)
    report, _ = run(ROWS, drive, apply=True)
    assert report.counts == {"written": 0, "planned": 0, "done": 3, "skipped": 0}
    assert len(drive.writes) == 3  # 2回目は1回も書かない


# --- 書く前の照合 ---

@pytest.mark.parametrize("bad_private", [
    {},                                             # 見えない札が無い（n8n 時代の文書など）
    {"video_id": VID_A},                            # job_id が無い
    {"job_id": JOB_A},                              # video_id が無い
    private(JOB_B, VID_A),                          # job_id が違う
    private(JOB_A, VID_B),                          # video_id が違う
])
def test_bf_private_tags_mismatch_is_skipped(bad_private):
    tags = fresh_tags()
    tags[DOC_A] = DocumentTags(bad_private, {})
    drive = FakeDrive(tags)
    report, lines = run(ROWS, drive, apply=True)
    assert all(doc != DOC_A for doc, _ in drive.writes)
    assert report.counts["skipped"] == 1 and report.counts["written"] == 2
    assert any("飛ばした" in line and "見えない札" in line for line in lines)


def test_bf_public_tag_with_other_value_is_skipped_not_overwritten():
    tags = fresh_tags()
    tags[DOC_A] = DocumentTags(private(JOB_A, VID_A), {"video_id": VID_B})
    drive = FakeDrive(tags)
    report, lines = run(ROWS, drive, apply=True)
    assert all(doc != DOC_A for doc, _ in drive.writes)
    assert drive.tags[DOC_A].public == {"video_id": VID_B}
    assert report.counts["skipped"] == 1
    assert any("飛ばした" in line and "公開の札が違う" in line for line in lines)


def test_bf_read_failure_is_skipped_and_continues():
    drive = FakeDrive(fresh_tags(), read_errors={DOC_A: GoogleError(GoogleError.PERMANENT, 404, "notFound")})
    report, lines = run(ROWS, drive, apply=True)
    assert report.counts == {"written": 2, "planned": 0, "done": 0, "skipped": 1}
    assert not report.stopped


# --- 止まる条件 ---

def _assert_stopped_after_first(report, drive):
    assert report.stopped
    assert drive.writes == [(DOC_A, VID_A)]  # 残りは書かない
    assert DOC_B not in drive.reads and DOC_C not in drive.reads


def test_bf_stops_when_private_tags_changed_after_write():
    drive = FakeDrive(fresh_tags(), clobber=lambda before, vid: DocumentTags(
        {"video_id": before.private["video_id"]}, {"video_id": vid}))  # job_id が消えた
    report, _ = run(ROWS, drive, apply=True)
    _assert_stopped_after_first(report, drive)


def test_bf_stops_when_other_private_key_changed_after_write():
    tags = fresh_tags()
    tags[DOC_A] = DocumentTags(private(JOB_A, VID_A, extra="keep"), {})
    drive = FakeDrive(tags, clobber=lambda before, vid: DocumentTags(
        private(JOB_A, VID_A), {"video_id": vid}))  # ほかのキーが消えた
    report, _ = run(ROWS, drive, apply=True)
    _assert_stopped_after_first(report, drive)


def test_bf_stops_when_other_public_key_changed_after_write():
    tags = fresh_tags()
    tags[DOC_A] = DocumentTags(private(JOB_A, VID_A), {"other": "1"})
    drive = FakeDrive(tags, clobber=lambda before, vid: DocumentTags(dict(before.private), {"video_id": vid}))
    report, _ = run(ROWS, drive, apply=True)
    _assert_stopped_after_first(report, drive)


def test_bf_stops_when_public_tag_missing_after_write():
    drive = FakeDrive(fresh_tags(), drop_write=True)
    report, _ = run(ROWS, drive, apply=True)
    _assert_stopped_after_first(report, drive)


def test_bf_stops_when_reread_fails():
    drive = FakeDrive(fresh_tags())
    original = drive.read_tags
    calls = {"n": 0}

    def flaky(document_id):
        calls["n"] += 1
        if calls["n"] == 2:
            raise GoogleError(GoogleError.TRANSIENT, 503, None)
        return original(document_id)

    drive.read_tags = flaky
    report, _ = run(ROWS, drive, apply=True)
    assert report.stopped and drive.writes == [(DOC_A, VID_A)]


@pytest.mark.parametrize("where", ["read", "write"])
def test_bf_stops_on_auth_error(where):
    auth = GoogleError(GoogleError.AUTH_EXPIRED, 400, "invalid_grant")
    kwargs = {"read_errors": {DOC_A: auth}} if where == "read" else {"write_errors": {DOC_A: auth}}
    drive = FakeDrive(fresh_tags(), **kwargs)
    report, lines = run(ROWS, drive, apply=True)
    assert report.stopped
    assert all(doc == DOC_A for doc, _ in drive.writes)
    assert DOC_B not in drive.reads


def test_bf_auth_error_stops_dry_run_too():
    drive = FakeDrive(fresh_tags(), read_errors={DOC_A: GoogleError(GoogleError.AUTH_EXPIRED, 400, "invalid_grant")})
    report, _ = run(ROWS, drive, apply=False)
    assert report.stopped and DOC_B not in drive.reads


def test_bf_rerun_after_stop_skips_done_and_continues():
    drive = FakeDrive(fresh_tags(), write_errors={DOC_B: GoogleError(GoogleError.AUTH_EXPIRED, 400, "invalid_grant")})
    first, _ = run(ROWS, drive, apply=True)
    assert first.stopped
    drive.write_errors.clear()
    second, _ = run(ROWS, drive, apply=True)
    assert second.counts == {"written": 2, "planned": 0, "done": 1, "skipped": 0}


# --- 出力 ---

def test_bf_output_never_shows_full_document_id():
    tags = fresh_tags()
    tags[DOC_C] = DocumentTags({}, {})
    drive = FakeDrive(tags, write_errors={DOC_B: GoogleError(GoogleError.PERMANENT, 403, "x")})
    report, lines = run(ROWS, drive, apply=True)
    text = "\n".join(lines)
    for doc in (DOC_A, DOC_B, DOC_C):
        assert doc not in text
        assert f"{doc[:4]}…（{len(doc)}桁）" in text
    assert "書いた" in text and "合計" in text
    assert JOB_A not in text  # 内部の job_id も出さない


def test_bf_summary_line_has_counts():
    drive = FakeDrive(fresh_tags())
    _, lines = run(ROWS, drive, apply=False)
    assert lines[-1] == "合計：書いた 0 本／書く予定 3 本／済み 0 本／飛ばした 0 本"


def test_bf_main_exit_codes(monkeypatch, tmp_path):
    from docs_worker.job_store import JobStore
    class Report:
        def __init__(self, stopped):
            self.stopped = stopped

    seen = {}
    JobStore(tmp_path / "w.db")
    monkeypatch.setattr(backfill, "load_settings", lambda: _Settings(tmp_path / "w.db"))
    monkeypatch.setattr(backfill, "_build_publisher", lambda settings: "publisher")

    def fake_run(store, publisher, apply, out=print):
        seen["apply"] = apply
        return Report(stopped=False)

    monkeypatch.setattr(backfill, "run_backfill", fake_run)
    assert backfill.main([]) == 0 and seen["apply"] is False
    assert backfill.main(["--apply"]) == 0 and seen["apply"] is True
    monkeypatch.setattr(backfill, "run_backfill", lambda *a, **k: Report(stopped=True))
    assert backfill.main(["--apply"]) == 1


# --- レビュー (A) 指摘2：更新の成否が分からないときは読み直す ---

UNCERTAIN = [GoogleError(GoogleError.TRANSIENT, None, "network"), GoogleError(GoogleError.TRANSIENT, 503, None)]


@pytest.mark.parametrize("error", UNCERTAIN)
def test_bf_uncertain_write_that_applied_is_written_after_reread(error):
    drive = FakeDrive(fresh_tags(), errors_after_write={DOC_A: error})
    report, lines = run(ROWS, drive, apply=True)
    assert drive.reads[:2] == [DOC_A, DOC_A]  # 誤りのあとに同じ文書を読み直している
    assert report.counts == {"written": 3, "planned": 0, "done": 0, "skipped": 0}
    assert not report.stopped


@pytest.mark.parametrize("error", UNCERTAIN)
def test_bf_uncertain_write_not_applied_stops(error):
    """成否の分からない書き込みのあと、読み直して公開の札が付いていなければ止まる（設計書 §6-2 の止まる条件）。"""
    drive = FakeDrive(fresh_tags(), write_errors={DOC_A: error})
    report, lines = run(ROWS, drive, apply=True)
    assert drive.reads[:2] == [DOC_A, DOC_A]
    _assert_stopped_after_first(report, drive)
    assert any("公開の札が付いていない" in line for line in lines)


@pytest.mark.parametrize("error", UNCERTAIN)
def test_bf_uncertain_write_with_unexpected_tags_stops(error):
    drive = FakeDrive(fresh_tags(), errors_after_write={DOC_A: error},
                      clobber=lambda before, vid: DocumentTags({}, {"video_id": vid}))
    report, _ = run(ROWS, drive, apply=True)
    _assert_stopped_after_first(report, drive)


@pytest.mark.parametrize("error", UNCERTAIN)
def test_bf_uncertain_write_then_reread_failure_stops(error):
    drive = FakeDrive(fresh_tags(), write_errors={DOC_A: error})
    original = drive.read_tags

    def reread_fails(document_id):
        if len(drive.reads) >= 1 and drive.writes:
            drive.reads.append(document_id)
            raise GoogleError(GoogleError.TRANSIENT, 503, None)
        return original(document_id)

    drive.read_tags = reread_fails
    report, _ = run(ROWS, drive, apply=True)
    _assert_stopped_after_first(report, drive)


def test_bf_rejected_write_4xx_is_skipped_and_continues():
    drive = FakeDrive(fresh_tags(), write_errors={DOC_A: GoogleError(GoogleError.PERMANENT, 403, "x")})
    report, _ = run(ROWS, drive, apply=True)
    assert report.counts == {"written": 2, "planned": 0, "done": 0, "skipped": 1}
    assert not report.stopped


# --- レビュー (A) 指摘4：OAuth クライアントの認証の誤りで止まる ---

@pytest.mark.parametrize("apply", [False, True])
@pytest.mark.parametrize("error", ["invalid_client", "unauthorized_client"])
def test_bf_oauth_client_error_stops_with_one_token_request(apply, error):
    from tests.worker.test_google_docs_publisher import FakeSession, publisher, resp
    session = FakeSession(token=[resp(401, {"error": error})], requests_=[resp(200, {})])
    report, _ = run(ROWS, publisher(session), apply=apply)
    assert report.stopped
    assert len(session.token_calls) == 1
    assert session.request_calls == []  # Drive の GET も PATCH も送らない


# --- レビュー (A) 指摘3：DB が無ければ作らずに止まる ---

class _Settings:
    def __init__(self, db_path):
        self.db_path = str(db_path)
        self.pause_probe_interval_seconds = 1800.0


def _main_with_db(monkeypatch, db_path, argv=()):
    built = []
    monkeypatch.setattr(backfill, "load_settings", lambda: _Settings(db_path))
    monkeypatch.setattr(backfill, "_build_publisher", lambda settings: built.append(1) or FakeDrive({}))
    return backfill.main(list(argv)), built


@pytest.mark.parametrize("argv", [(), ("--apply",)])
def test_bf_main_missing_db_is_not_created_and_exits_2(monkeypatch, tmp_path, argv):
    db = tmp_path / "nowhere" / "worker.db"
    code, built = _main_with_db(monkeypatch, db, argv)
    assert code == 2 and built == []  # Drive の部品も作らない（要求 0 件）
    assert not db.exists() and not db.parent.exists()


def test_bf_main_db_without_jobs_table_exits_2(monkeypatch, tmp_path):
    import sqlite3
    db = tmp_path / "other.db"
    sqlite3.connect(db).close()
    code, built = _main_with_db(monkeypatch, db)
    assert code == 2 and built == []


def test_bf_main_existing_db_is_read(monkeypatch, tmp_path, capsys):
    from datetime import datetime, timezone
    from docs_worker.job_store import JobStore
    db = tmp_path / "worker.db"
    store = JobStore(db)
    now = datetime(2026, 11, 30, tzinfo=timezone.utc)
    job_id = store.add_videos([(VID_A, f"https://youtu.be/{VID_A}")], now).accepted[0]["job_id"]
    store.claim_next(now)
    store.save_document_id(job_id, DOC_A, now)
    monkeypatch.setattr(backfill, "load_settings", lambda: _Settings(db))
    drive = FakeDrive({DOC_A: DocumentTags(private(job_id, VID_A), {})})
    monkeypatch.setattr(backfill, "_build_publisher", lambda settings: drive)
    assert backfill.main([]) == 0
    assert "書く予定" in capsys.readouterr().out and drive.writes == []
