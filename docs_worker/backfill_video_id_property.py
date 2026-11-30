"""worker が前に作った文書に、公開の札 video_id を足す（設計書001-1 §6-2・図2）。

使い方（worker のコンテナの中）：
    python -m docs_worker.backfill_video_id_property          # 下見（何も書かない）
    python -m docs_worker.backfill_video_id_property --apply  # 書く（下見の結果を見せて許可を得てから）

書くのは、見えない札（appProperties）の video_id と job_id が、worker の DB の同じ行と両方同じ文書だけ。
n8n 時代の文書には見えない札が無いので、書く先から外れる。何度動かしても、済んだ分は「済み」で飛ばす。
"""

import argparse
import logging
import os
import sys
from dataclasses import dataclass, field

from docs_worker.google_docs_publisher import GoogleError
from docs_worker.job_store import JobStore, StoreUnavailable, TaggableDocument
from docs_worker.models import DocumentTags
from docs_worker.settings import SettingsError, load_settings

logger = logging.getLogger("docs_worker.backfill")

PUBLIC_KEY = "video_id"
# トークンの取り直しで、鍵そのもの（OAuth クライアント）が断られたときの理由。どの文書でも同じく失敗するので止まる
STOP_TOKEN_REASONS = frozenset({"token_invalid_client", "token_unauthorized_client"})


class _Stop(Exception):
    """残りを書かずに止まる。"""


@dataclass
class BackfillReport:
    counts: dict = field(default_factory=lambda: {"written": 0, "planned": 0, "done": 0, "skipped": 0})
    stopped: bool = False
    stop_reason: str | None = None


def mask_document_id(document_id: str) -> str:
    """ドキュメント ID は先頭4文字＋桁数だけを出す。"""
    return f"{document_id[:4]}…（{len(document_id)}桁）"


def _without_public_key(tags: DocumentTags) -> dict:
    return {k: v for k, v in tags.public.items() if k != PUBLIC_KEY}


def _verify_after_write(before: DocumentTags, after: DocumentTags, video_id: str) -> str | None:
    """読み直した札を確かめる。問題があれば理由を返す。"""
    if after.public.get(PUBLIC_KEY) != video_id:
        return "読み直しても公開の札が付いていない"
    if after.private != before.private:
        return "見えない札が足す前と違う"
    if _without_public_key(after) != _without_public_key(before):
        return "ほかの公開の札が足す前と違う"
    return None


def _stop_if_auth(exc: GoogleError) -> None:
    """Google の許可切れか、OAuth クライアントが断られたなら止まる（設計書001-1 §6-2 の「認証の誤り」）。"""
    if exc.kind == GoogleError.AUTH_EXPIRED or exc.reason in STOP_TOKEN_REASONS:
        raise _Stop(f"Google の認証の誤り（{exc.error_code}）") from None


def _tag_one(publisher, item: TaggableDocument, apply: bool) -> tuple[str, str | None]:
    """1本を判断し、--apply なら書いて確かめる。戻り値は（結果の種類, 理由）。止まるときは _Stop。"""
    try:
        before = publisher.read_tags(item.document_id)
    except GoogleError as exc:
        _stop_if_auth(exc)
        return "skipped", f"札を読めなかった（{exc.error_code}）"

    if before.private.get("video_id") != item.video_id or before.private.get("job_id") != item.job_id:
        return "skipped", "見えない札が DB と違う・無い"
    current = before.public.get(PUBLIC_KEY)
    if current == item.video_id:
        return "done", None
    if current is not None:
        return "skipped", "公開の札が違う"
    if not apply:
        return "planned", None

    try:
        publisher.add_public_video_id(item.document_id, item.video_id)
    except GoogleError as exc:
        _stop_if_auth(exc)
        if exc.kind != GoogleError.TRANSIENT:
            return "skipped", f"書けなかった（{exc.error_code}）"  # 4xx：Drive が断った（書かれていない）
        # 通信断・5xx・429：書けたかどうか分からない。読み直して、付いていなければ下で止まる（§6-2）

    try:
        after = publisher.read_tags(item.document_id)
    except GoogleError as exc:
        raise _Stop(f"書いたあとに読み直せなかった（{exc.error_code}）") from None
    problem = _verify_after_write(before, after, item.video_id)
    if problem:
        raise _Stop(problem)
    return "written", None


LABELS = {"written": "書いた", "planned": "書く予定", "done": "済み", "skipped": "飛ばした"}


def run_backfill(store, publisher, apply: bool, out=print) -> BackfillReport:
    """DB の対象を順に、札を読む → 判断 → （--apply のときだけ）足す → 読み直して確かめる。"""
    report = BackfillReport()
    for item in store.documents_to_tag():
        where = f"{item.video_id} {mask_document_id(item.document_id)}"
        try:
            kind, reason = _tag_one(publisher, item, apply)
        except _Stop as stop:
            report.stopped = True
            report.stop_reason = str(stop)
            out(f"止まった：{where}（{stop}）。残りは書いていません")
            break
        report.counts[kind] += 1
        out(f"{LABELS[kind]}：{where}" + (f"（{reason}）" if reason else ""))
    c = report.counts
    out(f"合計：書いた {c['written']} 本／書く予定 {c['planned']} 本／済み {c['done']} 本／飛ばした {c['skipped']} 本")
    return report


def _build_publisher(settings):
    # 起動口と同じ作り方（同じ鍵・同じ保存先フォルダ）を使う
    from docs_worker.main import build_publisher
    return build_publisher(settings)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="worker が前に作った文書に公開の札 video_id を足す（既定は下見）")
    parser.add_argument("--apply", action="store_true", help="本当に書く（下見の結果を見て許可を得てから）")
    args = parser.parse_args(argv)
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO").upper(),
                        format="[%(asctime)s] [%(levelname)s] [%(name)s] %(message)s")
    logging.getLogger("urllib3").setLevel(logging.WARNING)
    try:
        settings = load_settings()
    except SettingsError as exc:
        logger.error("始められません: %s", exc)
        return 2
    try:
        # 下見でも DB を作らないよう、今ある DB を読むだけで開く（パスの誤りを「対象0本」にしない）
        store = JobStore(settings.db_path, read_only=True)
    except StoreUnavailable as exc:
        logger.error("始められません: %s（WORKER_DB_PATH を確かめてください）", exc)
        return 2
    publisher = _build_publisher(settings)
    print("書く（--apply）" if args.apply else "下見（何も書きません）")
    report = run_backfill(store, publisher, apply=args.apply)
    return 1 if report.stopped else 0


if __name__ == "__main__":
    sys.exit(main())
