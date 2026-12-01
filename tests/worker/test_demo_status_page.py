"""手元のデモの道具（scripts/demo_status_page.py）のテスト（設計書001-2 step 4。実装レビュー youtube:8 の指摘1・5・6）。"""

import importlib.util
import re
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from docs_worker.job_store import DocKind, JobStatus, JobStore

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "demo_status_page.py"
T0 = datetime.now(timezone.utc) - timedelta(hours=1)

_spec = importlib.util.spec_from_file_location("demo_status_page", SCRIPT)
demo = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(demo)


def _source_db(path: Path, processing: bool = False, paused: bool = False) -> Path:
    """写した DB の代わり（合成）。完了3本。必要なら、処理中の1本・待ちの1本・一時停止を足す。"""
    store = JobStore(path)
    for n in range(3):
        video = f"sample{n:05d}"
        (job_id,) = [a["job_id"] for a in store.add_videos([(video, f"https://youtu.be/{video}")], T0).accepted]
        store.claim_next(T0)
        store.save_caption(job_id, {"title": f"見本の題名{n}", "channel_name": "見本のチャンネル"}, T0)
        store.save_summary(job_id, {"summary_markdown": "x"}, {"cost_usd": 0.01, "seconds": 0.0}, T0)
        store.mark_document_creation_started(job_id, DocKind.SUMMARY, T0)
        store.save_document_id(job_id, f"DOC{n}", T0)
        store.complete(job_id, {"cost_usd": 0.01}, T0)
    if processing:
        store.add_videos([("inherit0001", "https://youtu.be/inherit0001"), ("inherit0002", "https://youtu.be/inherit0002")], T0)
        store.claim_next(T0)  # inherit0001 が処理中、inherit0002 が待ち
    if paused:
        store.pause("OpenAI の残高・利用上限切れ", T0)
    return path


# --- 指摘1：待ち受け先は 127.0.0.1 か Tailscale の住所だけ ---

@pytest.mark.parametrize("host", ["127.0.0.1", "100.104.162.52", "100.64.0.1", "100.127.255.254"])
def test_demo_accepts_loopback_and_tailscale_addresses(host):
    assert demo.checked_host(host) == host


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10", "10.0.0.5", "172.16.0.1", "100.63.255.255", "100.128.0.1",
                                  "8.8.8.8", "::", "::1", "localhost", "example.com", ""])
def test_demo_refuses_every_other_address(host):
    with pytest.raises(SystemExit):
        demo.checked_host(host)


@pytest.mark.parametrize("host", ["0.0.0.0", "192.168.1.10"])
def test_demo_does_not_copy_or_listen_for_a_refused_address(tmp_path, monkeypatch, host):
    """全インターフェースや LAN の住所では、複製も待ち受けも始まらない。"""
    source = _source_db(tmp_path / "copy.db")
    started = []
    monkeypatch.setattr(demo, "copy_database", lambda *a: started.append("copy"))
    monkeypatch.setattr(demo._WorkerServer, "run", lambda self: started.append("listen"))
    with pytest.raises(SystemExit) as stop:
        demo.main([str(source), "--host", host, "--port", "8469"])
    assert "Tailscale" in str(stop.value.code) and started == []


# --- 指摘5：写した DB にあった1本と一時停止から切り離す ---

def _rows(path: Path) -> dict:
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        return {r["video_id"] + "/" + r["job_id"]: dict(r) for r in conn.execute("SELECT * FROM jobs")}
    finally:
        conn.close()


@pytest.mark.parametrize("processing, paused", [(True, False), (False, True), (True, True)])
def test_demo_never_touches_inherited_jobs_and_runs_all_three_samples(tmp_path, monkeypatch, processing, paused):
    source = _source_db(tmp_path / "copy.db", processing=processing, paused=paused)
    work = tmp_path / "work.db"
    demo.copy_database(source, work)
    store = JobStore(work)
    detached = demo.detach_inherited(store)
    assert detached == (2 if processing else 0)
    assert store.pause_state().paused is False
    inherited = {key: row for key, row in _rows(work).items() if key.startswith("inherit")}
    samples = demo.load_samples(store)
    assert len(samples) == 3
    monkeypatch.setattr(demo.time, "sleep", lambda seconds: None)

    seen = []
    real_snapshot = store.status_snapshot

    for mode in demo.MODES:
        before = {j.job_id for j in real_snapshot(demo.now()).recent_completed}
        demo.run_one(store, samples[0], mode)
        snap = real_snapshot(demo.now())
        assert snap.processing is None  # 見本は最後まで流れた（処理中に残っていない）
        seen.append(mode)
        new = [j for j in snap.recent_completed + snap.failed if j.job_id not in before and j.video_id.startswith("sample")]
        assert new, mode
    assert seen == list(demo.MODES)

    # 継承した1本には、見本のデータを1つも書いていない（待ちのまま・字幕も要約も文書も無い）
    after = {key: row for key, row in _rows(work).items() if key.startswith("inherit")}
    assert after.keys() == inherited.keys()
    for key, row in after.items():
        assert row == inherited[key], key
        assert row["status"] == JobStatus.QUEUED and row["caption_json"] is None and row["summary_json"] is None
        assert row["document_id"] is None and row["completed_at"] is None
    # 元のファイル（写した DB）は変わっていない
    assert sum(1 for key in _rows(source) if key.startswith("sample")) == 3


def test_demo_skips_a_sample_that_is_already_waiting_in_the_copy(tmp_path, monkeypatch):
    """見本と同じ動画が、写した DB の待ちに残っていたら、その1本には触らない。"""
    source = _source_db(tmp_path / "copy.db")
    store = JobStore(source)
    store.add_videos([("sample00000", "https://youtu.be/sample00000")], T0)  # 完了済みと同じ動画が、もう一度待ちにある
    demo.detach_inherited(store)
    before = _rows(source)
    monkeypatch.setattr(demo.time, "sleep", lambda seconds: None)
    sample = next(s for s in demo.load_samples(store) if s["video_id"] == "sample00000")
    demo.run_one(store, sample, "normal")
    assert _rows(source) == before


# --- 指摘6：止めるときに、知らせを閉じて、複製した DB を消す ---

def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_demo_stops_within_10_seconds_and_removes_its_copy_while_a_stream_is_open(tmp_path):
    source = _source_db(tmp_path / "copy.db", processing=True, paused=True)
    port = _free_port()
    proc = subprocess.Popen([sys.executable, str(SCRIPT), str(source), "--host", "127.0.0.1", "--port", str(port)],
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True, cwd=str(ROOT))
    try:
        line = proc.stdout.readline()
        work_db = Path(re.search(r"複製した DB: (.+?/worker\.db)", line).group(1))
        for _ in range(100):
            try:
                urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
                break
            except Exception:
                time.sleep(0.1)
        assert work_db.exists()
        stream = urllib.request.urlopen(f"http://127.0.0.1:{port}/api/v1/status/events", timeout=10)
        assert stream.readline().startswith(b"event: mark")
        started = time.monotonic()
        proc.send_signal(signal.SIGTERM)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            pytest.fail("知らせを開いたままだと、10秒以内に終わりませんでした")
        assert time.monotonic() - started < 10
        assert proc.returncode in (-signal.SIGTERM, 0)
        assert not work_db.exists() and not work_db.parent.exists(), "複製した DB が残っています"
        assert source.exists()
    finally:
        if proc.poll() is None:
            proc.kill()
