"""起動口：設定を読み、Web と順番係を同じプロセスで立ち上げる（設計書001 §6-2）。

順番係（バックグラウンドの1本の処理ループ）は1つだけ動かす。
使い方：python -m docs_worker.main（コンテナの中では 0.0.0.0:8080 で受ける）
"""

import logging
import os
import sys
import threading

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
    app = create_app(store, secrets.intake_api_key, settings.jpy_per_usd)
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
    pacer = threading.Thread(target=runner.run_forever, name="pacer", daemon=True)
    pacer.start()
    logger.info("順番係を起動しました（間隔 %.0f 秒）", settings.pacer_interval_seconds)

    host = os.getenv("WORKER_HOST", "0.0.0.0")
    port = int(os.getenv("WORKER_PORT", "8080"))
    try:
        uvicorn.run(app, host=host, port=port, log_level="info", access_log=False, server_header=False)
    finally:
        runner.stop()
        pacer.join(timeout=5)
    return 0


if __name__ == "__main__":
    sys.exit(main())
