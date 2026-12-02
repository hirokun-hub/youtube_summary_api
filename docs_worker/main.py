"""起動口：設定を読み、Web と順番係を同じプロセスで立ち上げる（設計書001 §6-2）。

順番係（バックグラウンドの1本の処理ループ）は1つだけ動かす。
使い方：python -m docs_worker.main（コンテナの中では 0.0.0.0:8080 で受ける）
"""

import logging
import os
import sys
import threading
from contextlib import asynccontextmanager

import anyio
import uvicorn

from docs_worker.caption_client import CaptionClient
from docs_worker.google_docs_publisher import GoogleDocsPublisher
from docs_worker.job_runner import JobRunner
from docs_worker.job_store import JobStore
from docs_worker.settings import SettingsError, WorkerSettings, load_settings
from docs_worker.summarizer import Summarizer
from docs_worker.web import create_app

logger = logging.getLogger("docs_worker")


def build_store(settings: WorkerSettings) -> JobStore:
    return JobStore(settings.db_path, pause_probe_interval_seconds=settings.pause_probe_interval_seconds)


def build_publisher(settings: WorkerSettings) -> GoogleDocsPublisher:
    secrets = settings.secrets
    return GoogleDocsPublisher(
        secrets.google_oauth_client_id, secrets.google_oauth_client_secret, secrets.google_refresh_token,
        settings.drive_folder_id,
        token_url=settings.google_oauth_token_url,
        drive_base_url=settings.google_drive_api_base_url,
        upload_base_url=settings.google_drive_upload_base_url,
        docs_base_url=settings.google_docs_api_base_url,
    )


# 止めるときの時間の割り当て（Compose の停止の猶予は既定10秒。受付の待ち＋処理ループの待ちが、その中に収まるようにする）。
# 開いている知らせは、止まり始めたら自分で閉じる（web.py）ので、uvicorn の打ち切りの時間は、
# 処理中の受付（SQLite の書き込みの待ちなど）を終わらせる猶予として使える。打ち切りは、それでも終わらないものへの最後の手段
GRACEFUL_SHUTDOWN_SECONDS = 5
PACER_JOIN_SECONDS = 3


class _WorkerServer(uvicorn.Server):
    """シグナルを受けたら、uvicorn が止め始める前に、開いている知らせへ「終わる」合図を出す（web.py の shutting_down）。"""

    def __init__(self, config: uvicorn.Config, shutting_down: threading.Event, on_exit=None):
        super().__init__(config)
        self._shutting_down = shutting_down
        self._on_exit = on_exit  # 順番係に「新しい1本を取り出さない」と伝える（JobRunner.request_stop。ロックを取らない）

    def handle_exit(self, sig, frame):
        self._shutting_down.set()
        # 止まり始めたら、まず順番係に新しい1本を始めさせない。受信の途中の受付は、このあとも保存して 202 を返すが、
        # その1本を始めるのは次の起動（始めてすぐ止まると、要約の結果を保存できず、次の起動で同じ要約をもう一度頼む）
        if self._on_exit is not None:
            self._on_exit()
        super().handle_exit(sig, frame)


def worker_lifespan(runner):
    """アプリの終了処理で、処理ループを止めて終わりまで待つ（設計書001-2 §6-2「止め方」）。

    uvicorn 0.35.0 は、受け取ったシグナルで止まり終えたあとに、同じシグナルを自分にもう一度送る。
    SIGTERM で止めると uvicorn.run から戻らずにプロセスが終わり、main() の finally が動かないので、
    止める処理は、そのシグナルの送り直しより前に動くアプリの終了処理（lifespan の shutdown）に置く。"""

    @asynccontextmanager
    async def lifespan(app):
        yield
        runner.stop()
        pacer = getattr(app.state, "pacer", None)
        if pacer is not None and pacer.is_alive():
            await anyio.to_thread.run_sync(lambda: pacer.join(timeout=PACER_JOIN_SECONDS))
        if pacer is not None and pacer.is_alive():
            # 要約などの応答を待っている最中。待ち切れずに終わるので、その1本は次の起動で待ちの先頭へ戻る
            # （要約を呼び直す分の費用がかかることがある。反映は、処理中が「なし」のときに行う）
            logger.warning("処理ループは処理の途中で止まりきっていません（%d 秒待ちました）。このまま終了します", PACER_JOIN_SECONDS)
        else:
            logger.info("処理ループを止めました")

    return lifespan


def build(settings: WorkerSettings):
    store = build_store(settings)
    secrets = settings.secrets
    runner = JobRunner(
        store,
        CaptionClient(settings.caption_api_url, secrets.caption_api_key),
        Summarizer(secrets.openai_api_key, base_url=settings.openai_api_base_url),
        build_publisher(settings),
        settings.jpy_per_usd,
        interval_seconds=settings.pacer_interval_seconds,
    )
    app = create_app(store, secrets.intake_api_key, settings.jpy_per_usd,
                     status_page_origin=settings.status_page_origin, lifespan=worker_lifespan(runner),
                     on_accept=runner.wake)
    # 順番係（バックグラウンドの1本の処理ループ）。起動は main() が行い、止めて待つのは終了処理（worker_lifespan）が行う
    app.state.pacer = threading.Thread(target=runner.run_forever, name="pacer", daemon=True)
    return store, runner, app


def main() -> int:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                        format="[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s")
    # 通信ライブラリの細かいログ（要求の中身が出ることがある）は出さない
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    try:
        settings = load_settings()
    except SettingsError as exc:
        logger.error("起動を止めます: %s", exc)
        return 2

    store, runner, app = build(settings)
    app.state.pacer.start()
    logger.info("順番係を起動しました（間隔 %.0f 秒）", settings.pacer_interval_seconds)

    host = os.getenv("WORKER_HOST", "0.0.0.0")
    port = int(os.getenv("WORKER_PORT", "8080"))
    # 止め方は2段：シグナルを受けた時点で、順番係に「新しい1本を始めない」と伝える（request_stop。印を立てるだけ）。
    # 待っている順番係を起こして止め、終わりまで待つのは、アプリの終了処理（worker_lifespan）。ここの finally には置かない
    config = uvicorn.Config(app, host=host, port=port, log_level="info", access_log=False, server_header=False,
                            timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_SECONDS)
    _WorkerServer(config, app.state.shutting_down, on_exit=runner.request_stop).run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
