"""状態ページの手元のデモ（AGENTS.md「画面の見た目と動きの確かめ方」用の道具。本番では使わない）。

本物の状態ページのコード（docs_worker/web.py の create_app）を手元で動かし、写した DB の上で、worker の代わりに
見本の1本を、本物と同じ保存の操作・同じ順（字幕 → 要約 → 文書）で進める。外部（字幕 API・OpenAI・Google）は呼ばない。
写した DB は一時フォルダへ複製して使い、元のファイルは変えない。止めるときに複製を消す。
待ち受けは --host で指定した住所だけ。指定できるのは、自分だけに見える 127.0.0.1 か、この端末に Tailscale が割り当てている住所だけ
（0.0.0.0 や LAN の住所では起動しない。写した DB の題名や文書のリンクを、Tailscale の外へ出さないため）。
写した DB にあった待ち・処理中の1本と一時停止は、デモの見本と混ざらないように、複製の中で切り離す。

使い方（リポジトリの一番上で）:
  .venv/bin/python scripts/demo_status_page.py 写したDB --host 100.x.x.x --port 8460

流れる見本は、普通の1本 → 字幕で失敗した1本 → 要約で失敗した1本 のくり返し（失敗文書の段階の見た目と読み上げを確かめるため）。
"""

import argparse
import ipaddress
import random
import secrets
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from docs_worker.job_store import DocKind, JobStatus, JobStore, Stage  # noqa: E402
from docs_worker.main import _WorkerServer  # noqa: E402
from docs_worker.web import create_app  # noqa: E402

CAPTION_SECONDS = 4            # 字幕の段階を見せる時間
SUMMARY_SECONDS_MAX = 40       # 要約の段階を見せる時間の上限（見本の実際の要約の秒数を、ここまでで使う）
DOCUMENT_SECONDS = 6           # 文書の段階を見せる時間
FAILED_DOCUMENT_SECONDS = 25   # 失敗文書の段階を見せる時間（読み上げを確かめられる長さ）
IDLE_SECONDS = 3               # 1本終わってから、次の見本を受け付けるまで
QUEUED_SECONDS = 3             # 受け付けてから、処理中にするまで（待ちの帯が変わるのを見せる）
MODES = ("normal", "caption_failed", "summary_failed")
TAILSCALE_NET = ipaddress.ip_network("100.64.0.0/10")  # Tailscale が端末に割り当てる住所の範囲
PARKED_UNTIL = 9_999_999_999.0  # 写した DB にあった待ちの1本を、デモの間は取り出さない（遠い先の時刻）


TAILSCALE_COMMANDS = ("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale")


def tailscale_addresses() -> set[str]:
    """この端末に Tailscale が割り当てている IPv4 の住所（`tailscale ip -4`）。調べられなければ空。"""
    for command in TAILSCALE_COMMANDS:
        path = shutil.which(command)
        if not path:
            continue
        try:
            result = subprocess.run([path, "ip", "-4"], capture_output=True, text=True, timeout=10)
        except (OSError, subprocess.SubprocessError):
            continue
        if result.returncode == 0:
            return {line.strip() for line in result.stdout.splitlines() if line.strip()}
    return set()


def checked_host(host: str) -> str:
    """待ち受ける住所を確かめる。通すのは、127.0.0.1 の仲間か、この端末に Tailscale が割り当てている住所だけ。

    100.64.0.0/10 の範囲に入っているだけでは通さない（ほかの VPN や回線の会社も同じ範囲を使うことがある）。
    Tailscale に聞いて、この端末の住所と一致したときだけ通す。聞けないときも止める。"""
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        raise SystemExit(f"--host は IP アドレスで指定してください（名前は使えません）: {host!r}") from None
    if address.version == 4 and address.is_loopback:
        return host
    if address.version == 4 and address in TAILSCALE_NET:
        assigned = tailscale_addresses()
        if str(address) in assigned:
            return host
        raise SystemExit(f"--host の {host!r} は、この端末に Tailscale が割り当てている住所ではありません"
                         f"（Tailscale が答えた住所: {sorted(assigned) or '調べられませんでした'}）。"
                         "`tailscale ip -4` の住所を指定してください")
    raise SystemExit(f"--host に指定できるのは 127.0.0.1 か、この端末の Tailscale の住所だけです: {host!r}"
                     "（0.0.0.0 や LAN の住所では、Tailscale の外からも見えてしまいます）")


def checked_port(value: str) -> int:
    """待ち受けるポート（1〜65535）。0 は、空いている番号が勝手に選ばれて、ページに書く住所と合わなくなるので不可。"""
    try:
        port = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"ポートは数字で指定してください: {value!r}") from None
    if not 1 <= port <= 65535:
        raise argparse.ArgumentTypeError(f"ポートは 1〜65535 で指定してください: {value!r}")
    return port


def now() -> datetime:
    return datetime.now(timezone.utc)


def load_samples(store: JobStore) -> list[dict]:
    """写した DB の完了済みの記録から、見本にする動画（題名・チャンネル名・要約の秒数）を取る。

    同じ動画が、写した DB の待ち・やり直し待ち・処理中に残っているものは、先に外してから数を絞る
    （その動画は受け付けてもまとめられるだけで、見本として流せないため）。"""
    with store._read() as conn:
        rows = conn.execute(
            "SELECT * FROM jobs WHERE status = ? AND caption_json IS NOT NULL AND summary_json IS NOT NULL"
            " AND video_id NOT IN (SELECT video_id FROM jobs WHERE status IN (?, ?, ?))"
            " ORDER BY completed_at DESC LIMIT 30",
            (JobStatus.COMPLETED, JobStatus.QUEUED, JobStatus.RETRY_WAIT, JobStatus.PROCESSING)).fetchall()
        jobs = [store._to_job(row) for row in rows]
    return [{"video_id": j.video_id, "source_url": j.source_url, "caption": j.caption, "summary": j.summary,
             "seconds": float(j.summary_seconds or 20.0), "cost_usd": float(j.cost_usd or 0.01)} for j in jobs]


def detach_inherited(store: JobStore) -> int:
    """写した DB にあった、終わっていない1本と一時停止を、デモの見本から切り離す（複製した DB にだけ書く）。

    処理中だった1本は待ちへ戻し、待ち・やり直し待ちの1本は、デモの間は取り出されない時刻へ送る（中身は変えない）。
    一時停止は解く（止まったままだと、見本が1本も始まらない）。切り離した本数を返す。"""
    store.requeue_interrupted(now())
    store.resume()
    with store._tx() as conn:
        cursor = conn.execute("UPDATE jobs SET not_before = ? WHERE status IN (?, ?)",
                              (PARKED_UNTIL, JobStatus.QUEUED, JobStatus.RETRY_WAIT))
        return cursor.rowcount


def _claim(store: JobStore, job_id: str) -> None:
    """デモが受け付けた1本だけを処理中にする。別の1本が出てきたら、触らずに止める。"""
    job = store.claim_next(now())
    if job is None or job.job_id != job_id:
        raise RuntimeError("デモが受け付けた1本を処理中にできませんでした")


def _skip_retry_wait(store: JobStore, job_id: str) -> None:
    """デモだけの近道：1回目の失敗のあとの「やり直し待ち（1分）」を待たずに、すぐ2回目へ進める（複製した DB にだけ書く）。"""
    with store._tx() as conn:
        conn.execute("UPDATE jobs SET not_before = 0 WHERE job_id = ?", (job_id,))


def _fail_twice(store: JobStore, job_id: str, stage: str, failure: dict, wait_seconds: float) -> None:
    """同じ段階で2回失敗させて、失敗文書を作ると決まった状態にする（本物の record_failure が doc_kind を決める）。"""
    store.record_failure(job_id, stage, failure, now())
    _skip_retry_wait(store, job_id)
    _claim(store, job_id)
    time.sleep(wait_seconds)
    store.record_failure(job_id, stage, failure, now())


def run_one(store: JobStore, sample: dict, mode: str) -> None:
    """見本の1本を、受付から完了まで進める。"""
    accepted = store.add_videos([(sample["video_id"], sample["source_url"])], now()).accepted
    if not accepted:
        return  # 同じ動画が、写した DB の待ちに残っている。その1本には触らず、次の見本へ
    job_id = accepted[0]["job_id"]
    # 本物の順番係と同じく、字幕 API を次に呼んでよい時刻まで待ってから始める（「次の1本まで あと◯秒」を見せる）。
    # 始めるときに、本物と同じく「いま＋1分＋余裕」を次に呼んでよい時刻として残す
    allowed = store.caption_next_allowed_at()
    until_allowed = (allowed - now()).total_seconds() if allowed else 0.0
    time.sleep(max(QUEUED_SECONDS, until_allowed + 0.5))
    _claim(store, job_id)
    store.set_caption_next_allowed_at(now() + timedelta(seconds=61))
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


def copy_database(source_path: Path, work_db: Path) -> None:
    """元は読み取り専用で開いて、複製する。"""
    source = sqlite3.connect(f"file:{source_path.resolve()}?mode=ro", uri=True)
    try:
        target = sqlite3.connect(work_db)
        try:
            source.backup(target)
        finally:
            target.close()
    finally:
        source.close()


def cleanup_lifespan(work_dir: Path):
    """止めるときに、複製した DB を消す。uvicorn は、シグナルで止まり終えたあとに同じシグナルを自分へ送り直すので、
    main() の finally は動かない。片付けは、その前に動くアプリの終了処理（lifespan の shutdown）に置く。"""

    @asynccontextmanager
    async def lifespan(app):
        try:
            yield
        finally:
            shutil.rmtree(work_dir, ignore_errors=True)

    return lifespan


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("db", help="写した DB（このファイルは変えない。複製して使う）")
    parser.add_argument("--host", required=True, help="待ち受ける住所（127.0.0.1 か、この端末の Tailscale の住所だけ）")
    parser.add_argument("--port", type=checked_port, default=8460, help="待ち受けるポート（1〜65535）")
    parser.add_argument("--first", choices=MODES, default="normal", help="最初に流す見本")
    args = parser.parse_args(argv)  # ポートはここで確かめる（複製を作る前）
    host = checked_host(args.host)  # 複製を作る前・待ち受ける前に確かめる

    work_dir = Path(tempfile.mkdtemp(prefix="status-demo-"))
    try:  # ここから先は、どこで失敗しても複製を消す（止めるときは、アプリの終了処理が先に消す）
        work_db = work_dir / "worker.db"
        copy_database(Path(args.db), work_db)
        store = JobStore(work_db)
        detached = detach_inherited(store)
        samples = load_samples(store)
        if not samples:
            raise SystemExit("見本にできる記録がありません：写した DB に、字幕と要約のある完了済みの記録が無いか、"
                             "その動画がすべて待ち・やり直し待ちに残っています")
        origin = f"http://{host}:{args.port}"
        app = create_app(store, secrets.token_urlsafe(32), 155.0, status_page_origin=origin,
                         lifespan=cleanup_lifespan(work_dir))
        # 止めるときは、本番と同じ仕組みで、開いている知らせを先に閉じる（開いたままだと uvicorn が止まらない）
        config = uvicorn.Config(app, host=host, port=args.port, log_level="warning", access_log=False,
                                server_header=False, timeout_graceful_shutdown=5)
        server = _WorkerServer(config, app.state.shutting_down)
        threading.Thread(target=simulate, args=(store, samples, args.first), daemon=True).start()
        print(f"デモ: {origin}/ （複製した DB: {work_db}。見本の候補: {len(samples)}本。切り離した待ち: {detached}本。"
              "止めるには Ctrl+C）", flush=True)
        server.run()
    finally:
        shutil.rmtree(work_dir, ignore_errors=True)


if __name__ == "__main__":
    main()
