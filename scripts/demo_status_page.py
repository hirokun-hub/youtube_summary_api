"""状態ページの手元のデモ（AGENTS.md「画面の見た目と動きの確かめ方」用の道具。本番では使わない）。

本物の状態ページのコード（docs_worker/web.py の create_app）を手元で動かし、写した DB の上で、worker の代わりに
見本の1本を、本物と同じ保存の操作・同じ順（字幕 → 要約 → 文書）で進める。外部（字幕 API・OpenAI・Google）は呼ばない。
写した DB は一時フォルダへ複製して使い、元のファイルは変えない。待ち受けは --host で指定した住所だけ。

使い方（リポジトリの一番上で）:
  .venv/bin/python scripts/demo_status_page.py 写したDB --host 100.x.x.x --port 8460

流れる見本は、普通の1本 → 字幕で失敗した1本 → 要約で失敗した1本 のくり返し（失敗文書の段階の見た目と読み上げを確かめるため）。
"""

import argparse
import random
import secrets
import shutil
import sqlite3
import sys
import tempfile
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from docs_worker.job_store import DocKind, JobStatus, JobStore, Stage  # noqa: E402
from docs_worker.web import create_app  # noqa: E402

CAPTION_SECONDS = 4            # 字幕の段階を見せる時間
SUMMARY_SECONDS_MAX = 40       # 要約の段階を見せる時間の上限（見本の実際の要約の秒数を、ここまでで使う）
DOCUMENT_SECONDS = 6           # 文書の段階を見せる時間
FAILED_DOCUMENT_SECONDS = 25   # 失敗文書の段階を見せる時間（読み上げを確かめられる長さ）
IDLE_SECONDS = 12              # 1本終わってから、次の見本を受け付けるまで
QUEUED_SECONDS = 4             # 受け付けてから、処理中にするまで（待ちの帯が変わるのを見せる）
MODES = ("normal", "caption_failed", "summary_failed")


def now() -> datetime:
    return datetime.now(timezone.utc)


def load_samples(store: JobStore) -> list[dict]:
    """写した DB の完了済みの記録から、見本にする動画（題名・チャンネル名・要約の秒数）を取る。"""
    with store._read() as conn:
        rows = conn.execute("SELECT * FROM jobs WHERE status = ? AND caption_json IS NOT NULL AND summary_json IS NOT NULL"
                            " ORDER BY completed_at DESC LIMIT 30", (JobStatus.COMPLETED,)).fetchall()
        jobs = [store._to_job(row) for row in rows]
    return [{"video_id": j.video_id, "source_url": j.source_url, "caption": j.caption, "summary": j.summary,
             "seconds": float(j.summary_seconds or 20.0), "cost_usd": float(j.cost_usd or 0.01)} for j in jobs]


def _skip_retry_wait(store: JobStore, job_id: str) -> None:
    """デモだけの近道：1回目の失敗のあとの「やり直し待ち（1分）」を待たずに、すぐ2回目へ進める（複製した DB にだけ書く）。"""
    with store._tx() as conn:
        conn.execute("UPDATE jobs SET not_before = 0 WHERE job_id = ?", (job_id,))


def _fail_twice(store: JobStore, job_id: str, stage: str, failure: dict, wait_seconds: float) -> None:
    """同じ段階で2回失敗させて、失敗文書を作ると決まった状態にする（本物の record_failure が doc_kind を決める）。"""
    store.record_failure(job_id, stage, failure, now())
    _skip_retry_wait(store, job_id)
    again = store.claim_next(now())
    if again is None or again.job_id != job_id:
        raise RuntimeError("デモの見本を、もう一度処理中にできませんでした")
    time.sleep(wait_seconds)
    store.record_failure(job_id, stage, failure, now())


def run_one(store: JobStore, sample: dict, mode: str) -> None:
    """見本の1本を、受付から完了まで進める。"""
    store.add_videos([(sample["video_id"], sample["source_url"])], now())
    time.sleep(QUEUED_SECONDS)
    job = store.claim_next(now())
    if job is None:
        return
    job_id = job.job_id
    title = {"title": (sample["caption"] or {}).get("title"), "channel_name": (sample["caption"] or {}).get("channel_name")}
    time.sleep(CAPTION_SECONDS)
    if mode == "caption_failed":
        _fail_twice(store, job_id, Stage.CAPTION, {"error_code": "TRANSCRIPT_DISABLED", "metadata": title}, CAPTION_SECONDS)
        kind = DocKind.CAPTION_FAILED
    else:
        store.save_caption(job_id, sample["caption"], now())
        if mode == "summary_failed":
            time.sleep(6)
            _fail_twice(store, job_id, Stage.SUMMARY, {"error_code": "OPENAI_400"}, 6)
            kind = DocKind.SUMMARY_FAILED
        else:
            time.sleep(min(sample["seconds"], SUMMARY_SECONDS_MAX))
            store.save_summary(job_id, sample["summary"], {"cost_usd": sample["cost_usd"], "seconds": sample["seconds"]},
                               now())
            kind = DocKind.SUMMARY
    store.mark_document_creation_started(job_id, kind, now())
    time.sleep(DOCUMENT_SECONDS if mode == "normal" else FAILED_DOCUMENT_SECONDS)
    store.save_document_id(job_id, "demo-" + secrets.token_hex(8), now())  # デモの文書は無い（リンクは開けない）
    store.complete(job_id, {"cost_usd": sample["cost_usd"] if mode == "normal" else 0.0,
                            "summary_seconds": sample["seconds"] if mode == "normal" else None}, now())


def simulate(store: JobStore, samples: list[dict], first_mode: str) -> None:
    turn = MODES.index(first_mode)
    while True:
        try:
            run_one(store, random.choice(samples), MODES[turn % len(MODES)])
        except Exception as exc:  # デモは止めない。次の見本へ進む
            print(f"デモの見本の途中で失敗しました: {exc!r}", file=sys.stderr, flush=True)
        turn += 1
        time.sleep(IDLE_SECONDS)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("db", help="写した DB（このファイルは変えない。複製して使う）")
    parser.add_argument("--host", required=True, help="待ち受ける住所（Tailscale の住所か 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8460)
    parser.add_argument("--first", choices=MODES, default="normal", help="最初に流す見本")
    args = parser.parse_args()

    work_dir = Path(tempfile.mkdtemp(prefix="status-demo-"))
    work_db = work_dir / "worker.db"
    source = sqlite3.connect(f"file:{Path(args.db).resolve()}?mode=ro", uri=True)  # 元は読み取り専用で開いて複製する
    try:
        target = sqlite3.connect(work_db)
        source.backup(target)
        target.close()
    finally:
        source.close()
    store = JobStore(work_db)
    store.requeue_interrupted(now())  # 写した時点で処理中だった1本があれば、待ちへ戻す（デモの見本と混ざらないように）
    samples = load_samples(store)
    if not samples:
        shutil.rmtree(work_dir, ignore_errors=True)
        sys.exit("写した DB に、見本にできる完了済みの記録がありません")
    threading.Thread(target=simulate, args=(store, samples, args.first), daemon=True).start()
    origin = f"http://{args.host}:{args.port}"
    app = create_app(store, secrets.token_urlsafe(32), 155.0, status_page_origin=origin)
    print(f"デモ: {origin}/ （複製した DB: {work_db}。止めるには Ctrl+C）", flush=True)
    try:
        uvicorn.run(app, host=args.host, port=args.port, log_level="warning", access_log=False, server_header=False)
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
