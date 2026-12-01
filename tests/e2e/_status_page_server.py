"""状態ページの e2e（設計書001-2 の E2E-01〜04）で使う、手元のサーバー。

一時 DB の上で、本物の `create_app`（docs_worker/web.py）を 127.0.0.1 で動かす。worker の処理ループは動かさず、
テストが JobStore の本物の保存の操作を呼んで段階を進める。時計（clock）はテストから動かせる。
サーバーを止める／動かし直す操作と、画面の入れ替え用の入口（/api/v1/status/page）だけをわざと壊す操作を持つ
（壊すのは、この道具がアプリの外側にかぶせた層。本物のコードは変えない）。

手で画面を見るとき（mobile-check など）:
  .venv/bin/python -m tests.e2e._status_page_server --port 8461 [--host 127.0.0.1] [--scene summary]
"""

import argparse
import asyncio
import socket
import tempfile
import threading
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import uvicorn

from docs_worker.job_store import DocKind, JobStore, Stage
from docs_worker.web import STATUS_EVENTS_PATH, STATUS_PAGE_PATH, create_app

INTAKE_KEY = "e2e-" + "k" * 36  # 一時 DB への受付だけに使う、秘密ではない値


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def video_id(n: int) -> str:
    return f"video{n:06d}"  # 11文字


class _PageFaults:
    """画面の入れ替え用の入口だけを、わざと壊す・遅らせる層（ASGI）。受けた数と、同時に読まれた最大の数も数える。"""

    def __init__(self, app):
        self.app = app
        self.fail_next = 0          # 次の N 回を 502 にする
        self.delay_next = 0.0       # 次の1回だけ、この秒数遅らせる
        self.stall = False          # True の間、本文を途中まで返して止まる
        self.hold_events = False    # True の間、知らせの入口が返事を始めない（つながりかけのまま）
        self.drops = 0              # drop_events() を呼んだ回数（開いている知らせは、数が変わったら切る）
        self.page_requests = 0
        self.last_page_request_at = 0.0  # 最後に画面を読みに来た時刻（time.time()）
        self.page_request_times: list[float] = []  # 画面を読みに来た時刻の並び（time.monotonic()）
        self.max_concurrent = 0
        self._concurrent = 0
        self.requests_by_path: dict[str, int] = {}

    def drop_events(self) -> None:
        """いま開いている知らせを切る（画面の入口は生きたまま）。hold_events と合わせると、つなぎ直しを待たせておける。"""
        self.drops += 1

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        self.requests_by_path[path] = self.requests_by_path.get(path, 0) + 1
        if path == STATUS_EVENTS_PATH:
            while self.hold_events:
                await asyncio.sleep(0.05)
            drops = self.drops
            stream = asyncio.ensure_future(self.app(scope, receive, send))
            while not stream.done():
                if self.drops != drops:
                    stream.cancel()
                    break
                await asyncio.sleep(0.05)
            try:
                await stream
            except asyncio.CancelledError:
                pass
            return
        if path != STATUS_PAGE_PATH:
            await self.app(scope, receive, send)
            return
        self.page_requests += 1
        self.last_page_request_at = time.time()
        self.page_request_times.append(time.monotonic())
        self._concurrent += 1
        self.max_concurrent = max(self.max_concurrent, self._concurrent)
        try:
            if self.fail_next > 0:
                self.fail_next -= 1
                await send({"type": "http.response.start", "status": 502,
                            "headers": [(b"content-type", b"text/plain; charset=utf-8")]})
                await send({"type": "http.response.body", "body": b"Bad Gateway"})
                return
            if self.delay_next > 0:
                # 画面を作ってから遅らせる（遅れて届くのは、その時点の古い画面）
                delay, self.delay_next = self.delay_next, 0.0
                held = []

                async def hold(message):
                    held.append(message)

                await self.app(scope, receive, hold)
                await asyncio.sleep(delay)
                for message in held:
                    await send(message)
                return
            if not self.stall:
                await self.app(scope, receive, send)
                return

            async def stalled_send(message):
                if message["type"] == "http.response.body" and message.get("body"):
                    body = message["body"]
                    half = len(body) // 2
                    await send({"type": "http.response.body", "body": body[:half], "more_body": True})
                    while self.stall:  # 止めるのをやめるまで、残りを送らない
                        await asyncio.sleep(0.1)
                    await send({"type": "http.response.body", "body": body[half:],
                                "more_body": message.get("more_body", False)})
                else:
                    await send(message)

            await self.app(scope, receive, stalled_send)
        finally:
            self._concurrent -= 1


class StatusPageServer:
    """一時 DB と本物の create_app。with で使う。"""

    def __init__(self, start_at: datetime | None = None, host: str = "127.0.0.1", port: int | None = None,
                 db_path: Path | None = None):
        self.host = host
        self.port = port or free_port()
        self.origin = f"http://{host}:{self.port}"
        self._tmp = None
        if db_path is None:
            self._tmp = tempfile.TemporaryDirectory(prefix="status-e2e-")
            db_path = Path(self._tmp.name) / "worker.db"
        self.db_path = db_path
        self.store = JobStore(db_path)
        self._base = start_at or datetime.now(timezone.utc)
        self._base_mono = time.monotonic()
        self.faults: _PageFaults | None = None
        self._server: uvicorn.Server | None = None
        self._thread: threading.Thread | None = None
        self._app = None
        self._n = 0

    # --- 時計 ---

    def now(self) -> datetime:
        return self._base + timedelta(seconds=time.monotonic() - self._base_mono)

    def set_time(self, value: datetime) -> None:
        """サーバーの時計を value に合わせる（そこから実時間で進む）。"""
        self._base, self._base_mono = value, time.monotonic()

    # --- 起動と停止 ---

    def start(self) -> "StatusPageServer":
        assert self._server is None, "すでに動いています"
        self._app = create_app(self.store, INTAKE_KEY, 155.0, clock=self.now, status_page_origin=self.origin)
        previous = self.faults
        self.faults = _PageFaults(self._app)
        if previous is not None:  # 動かし直しても、数えた数は引き継ぐ
            self.faults.page_requests = previous.page_requests
            self.faults.page_request_times = previous.page_request_times
            self.faults.requests_by_path = previous.requests_by_path
        config = uvicorn.Config(self.faults, host=self.host, port=self.port, log_level="warning", access_log=False,
                                server_header=False, timeout_graceful_shutdown=2, lifespan="off")
        self._server = uvicorn.Server(config)
        self._thread = threading.Thread(target=self._server.run, name="status-e2e-server", daemon=True)
        self._thread.start()
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(f"{self.origin}/healthz", timeout=1)
                return self
            except Exception:
                time.sleep(0.05)
        raise AssertionError("手元のサーバーが起動しませんでした")

    def stop(self) -> None:
        """サーバーを止める（待ち受けを閉じる）。DB はそのまま残る。"""
        if self._server is None:
            return
        self.faults.stall = self.faults.hold_events = False
        self._app.state.shutting_down.set()  # 開いている知らせを、本物と同じ合図で閉じる
        self._server.should_exit = True
        self._thread.join(10)
        assert not self._thread.is_alive(), "手元のサーバーが止まりませんでした"
        self._server = self._thread = None

    def __enter__(self) -> "StatusPageServer":
        return self.start()

    def __exit__(self, *exc) -> None:
        self.stop()
        if self._tmp is not None:
            self._tmp.cleanup()

    @property
    def slots_active(self) -> int:
        return self._app.state.status_event_slots.active

    # --- 段階を進める操作（本物の JobStore の保存の操作を、worker と同じ順で呼ぶ） ---

    def accept(self, n: int | None = None) -> str:
        """1本を受け付ける。job_id を返す。"""
        if n is None:
            self._n += 1
            n = self._n
        result = self.store.add_videos([(video_id(n), f"https://youtu.be/{video_id(n)}")], self.now())
        return result.accepted[0]["job_id"]

    def claim(self) -> str:
        """待ちの先頭を処理中にする。"""
        job = self.store.claim_next(self.now())
        assert job is not None, "処理中にできる1本がありません"
        return job.job_id

    def save_caption(self, job_id: str, title: str = "動画の題名", channel: str = "チャンネル名") -> None:
        self.store.save_caption(job_id, {"title": title, "channel_name": channel}, self.now())

    def save_summary(self, job_id: str, cost_usd: float = 0.012) -> None:
        self.store.save_summary(job_id, {"summary_markdown": "要約"}, {"cost_usd": cost_usd, "seconds": 3.0},
                                self.now())

    def finish(self, job_id: str) -> None:
        """文書を作って完了にする。"""
        self.store.mark_document_creation_started(job_id, DocKind.SUMMARY, self.now())
        self.store.save_document_id(job_id, "DOC" + job_id[:8], self.now())
        self.store.complete(job_id, {"cost_usd": 0.012, "summary_seconds": 3.0}, self.now())

    def complete_new(self, title: str, n: int | None = None) -> str:
        """新しい1本を受け付けて、完了まで一気に進める（処理中の1本が無いときに使う）。"""
        self.accept(n)
        job_id = self.claim()
        self.save_caption(job_id, title)
        self.save_summary(job_id)
        self.finish(job_id)
        return job_id

    def fail_caption_twice(self, job_id: str, title: str | None = None) -> None:
        """字幕が2回失敗して、失敗文書を作る段階にする（処理中のまま）。"""
        failure = {"error_code": "TRANSCRIPT_DISABLED", "metadata": {"title": title} if title else {}}
        self.store.record_failure(job_id, Stage.CAPTION, failure, self.now())
        self.set_time(self.now() + timedelta(seconds=121))  # やり直しの待ち（1分）を、時計を進めて越える
        again = self.store.claim_next(self.now())
        assert again is not None and again.job_id == job_id
        self.store.record_failure(job_id, Stage.CAPTION, failure, self.now())
        assert self.store.get_job(job_id).doc_kind == DocKind.CAPTION_FAILED

    def fail_summary_twice(self, job_id: str) -> None:
        """要約が2回失敗して、失敗文書を作る段階にする（処理中のまま）。"""
        failure = {"error_code": "OPENAI_400"}
        self.store.record_failure(job_id, Stage.SUMMARY, failure, self.now())
        self.set_time(self.now() + timedelta(seconds=121))
        again = self.store.claim_next(self.now())
        assert again is not None and again.job_id == job_id
        self.store.record_failure(job_id, Stage.SUMMARY, failure, self.now())
        assert self.store.get_job(job_id).doc_kind == DocKind.SUMMARY_FAILED

    def fail_for_good(self, job_id: str) -> None:
        """失敗文書も作れず、失敗で確定にする。"""
        for _ in range(2):
            self.store.record_failure(job_id, Stage.CREATE, {"error_code": "NO_DOC"}, self.now())

    def pause(self, reason: str = "OpenAI の残高・利用上限切れ") -> None:
        self.store.pause(reason, self.now())

    def resume(self) -> None:
        self.store.resume()


def _seed_scene(server: StatusPageServer, scene: str) -> None:
    """手で画面を見るための見本（見本のデータ）。"""
    for i in range(3):
        server.complete_new(f"完了した見本の動画 {i + 1}")
    server.accept()
    server.accept()
    job_id = server.claim()
    if scene == "caption":
        return
    if scene == "caption_failed":
        server.fail_caption_twice(job_id, "字幕が取れなかった見本の動画")
        return
    server.save_caption(job_id, "処理中の見本の動画（長い題名でも折り返して収まることを確かめるための題名）")
    if scene == "summary_failed":
        server.fail_summary_twice(job_id)
    elif scene == "document":
        server.save_summary(job_id)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8461)
    parser.add_argument("--scene", default="summary",
                        choices=["caption", "summary", "document", "caption_failed", "summary_failed"])
    args = parser.parse_args()
    with StatusPageServer(host=args.host, port=args.port) as server:
        _seed_scene(server, args.scene)
        print(f"{server.origin}/ （止めるには Ctrl+C）", flush=True)
        try:
            while True:
                time.sleep(3600)
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    main()
