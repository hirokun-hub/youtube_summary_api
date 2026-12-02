"""web：受付 API・状態 API・状態ページ（設計書001 §6-2・§6-3）。業務規則は持たず、JobStore を呼ぶだけ。"""

import base64
import contextlib
import hashlib
import hmac
import html
import json
import logging
import math
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from typing import Callable

import anyio
from fastapi import FastAPI, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel, ConfigDict, ValidationError, model_validator
from starlette.datastructures import MutableHeaders
from starlette.responses import Response

from docs_worker.job_store import Job, JobStore, ProcessingProgress, ProgressStage, StepResult
from docs_worker.models import reason_label
from docs_worker.settings import validate_status_page_origin
from docs_worker.youtube_url import extract_video_id

logger = logging.getLogger(__name__)

MAX_BODY_BYTES = 1024 * 1024
_JST = timezone(timedelta(hours=9))

# 状態ページの CSP のもと（自動更新なしのとき、これがそのままヘッダになる）
_BASE_CSP = ("default-src 'none'; style-src 'unsafe-inline'; img-src https://i.ytimg.com; "
             "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")

SECURITY_HEADERS = {
    "Content-Security-Policy": _BASE_CSP,
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}

# 状態ページの自動更新（設計書001-2 §6-2）
STATUS_EVENTS_PATH = "/api/v1/status/events"   # 知らせの入口
STATUS_PAGE_PATH = "/api/v1/status/page"       # 画面の入れ替え用の入口
MAX_STATUS_STREAMS = 10                        # 知らせの同時接続の上限。超えたら 503
STATUS_EVENT_POLL_SECONDS = 2.0                # 目印を作り直す間隔（相手が切れたかの確かめも同じ間隔）
STATUS_EVENT_KEEPALIVE_SECONDS = 20.0          # 変化が無くても目印を送る間隔（生存確認）

# 状態ページに埋める script（定数1つ。外のファイルにしない。CSP の script-src は、この中身のハッシュだけを許す）。
# 中身は </script> を含めないこと。変えると CSP のハッシュも自動で変わる（設計書001-2 §6-2「埋める script」）
STATUS_PAGE_SCRIPT = r"""(() => {
"use strict";
const EVENTS = "/api/v1/status/events", PAGE = "/api/v1/status/page";
// 自動更新が動かないとき（EventSource が無い・途中で例外）だけ、60秒後に / を読み直す
let fellBack = false;
const fallback = () => { if (fellBack) return; fellBack = true; setTimeout(() => location.replace("/"), 60000); };
const guard = fn => (...args) => { try { return fn(...args); } catch (e) { fallback(); } };
try {
  const main = () => document.querySelector("main");
  // ブラウザの時計がずれていても正しく数えるため、サーバーの時刻との差を引く。
  // 差には画面が届くまでの時間が混ざるので、画面を入れ替えるたびに測り直し、いちばん小さい値を使い続ける
  // （届くのが遅かった画面で合わせ直すと、同じ段階の秒が巻き戻るため。小さい値ほど本当の差に近い）
  const skewOf = el => Date.now() - Number(el.dataset.now || Date.now());
  let skew = skewOf(main());
  const fmt = s => {
    s = Math.max(0, Math.floor(s));
    if (s >= 3600) return Math.floor(s / 3600) + "時間" + Math.floor(s % 3600 / 60) + "分";
    if (s >= 60) return Math.floor(s / 60) + "分" + (s % 60) + "秒";
    return s + "秒";
  };
  const tick = () => {
    const now = Date.now() - skew;
    for (const el of document.querySelectorAll("[data-since]")) el.textContent = fmt((now - Number(el.dataset.since)) / 1000);
    // 次の1本が始まるまでの残り（字幕 API を次に呼んでよい時刻まで）。数字を減らし、棒を伸ばす。0になったら「まもなく」に替える
    for (const el of document.querySelectorAll("[data-until]")) {
      const left = Number(el.dataset.until) - now, box = el.closest(".next");
      if (el.classList.contains("bar")) el.style.width = Math.min(100, Math.max(0, 100 - left / 600)) + "%";
      else el.textContent = fmt(Math.ceil(Math.max(0, left) / 1000));
      if (box && left <= 0) box.classList.add("soon");
    }
  };
  tick();
  setInterval(guard(tick), 1000);
  if (!main().dataset.mark) return;  // 2ページ目より後：時計だけ動かす
  if (!window.EventSource || !window.fetch || !window.DOMParser || !window.AbortController) { fallback(); return; }

  const pageMark = () => main().dataset.mark || "";
  let es = null, sseOk = false, synced = false, decided = false, lastMark = "", sseWait = 5, sseTimer = 0, watchdog = 0;
  let loading = false, again = false, pageWait = 5, pageTimer = 0, staleTimer = 0, busy = false;
  // 「自動更新」と出すのは、知らせが届いていて、画面が届いた中でいちばん新しい目印に追いついているときだけ。
  // 開いた直後、最初の知らせが届く（か、つながらないと分かる）までは、札を出さない（場所だけ取っておく）
  const show = () => {
    const on = sseOk && synced, badge = document.getElementById("live"), text = document.getElementById("live-text");
    if (badge) badge.className = "live " + (!decided ? "wait" : busy ? "busy" : on ? "on" : "off");
    if (text) text.textContent = !decided ? "自動更新" : busy ? "更新中…" : on ? "自動更新" : "再接続中";
  };
  setTimeout(guard(() => { if (!decided) { decided = true; show(); } }), 5000);  // 5秒たっても届かなければ「再接続中」

  // 費用のグラフで自分で選んだ日を覚える（今日を選び直したときも含む。一度も選んでいなければ空のまま）
  let pickedDate = "";
  document.addEventListener("change", guard(e => {
    const t = e.target;
    if (t && t.name === "cost-day" && t.checked) pickedDate = t.dataset.date || "";
  }));

  // 新しい目印が届いたのに、画面がなかなか追いつかないとき：2秒は「自動更新」のまま待ち（ふつうは一瞬で追いつく。
  // 変化のたびに札を赤くしない）、2秒たっても古い画面のままなら「再接続中」にする。追いついたら caughtUp で戻す
  const STALE_GRACE_MS = 2000;
  const behind = () => {
    if (staleTimer) return;
    staleTimer = setTimeout(guard(() => { staleTimer = 0; if (lastMark !== pageMark()) { synced = false; show(); } }), STALE_GRACE_MS);
  };
  const notBehind = () => { clearTimeout(staleTimer); staleTimer = 0; };
  const caughtUp = () => { notBehind(); synced = true; };

  // 新しい画面と今の画面を比べて、変わった所だけを書き換える（<main> を丸ごと入れ替えない。変わっていない画像・
  // 流れる棒・札を作り直すと、iPhone でチラついて見えるため）。同じものかどうかは、タグ・id・data-key・class で見分ける
  const sig = n => n.nodeType !== 1 ? "#" + n.nodeType
    : n.tagName + "#" + n.id + "|" + (n.getAttribute("data-key") || "") + "|" + (n.id ? "" : n.className);
  const morph = (a, b) => {
    if (a.nodeType !== 1) { if (a.nodeValue !== b.nodeValue) a.nodeValue = b.nodeValue; return; }
    if (a.id === "live") return;  // 札の見た目は show() が決める
    for (const at of Array.from(a.attributes)) if (!b.hasAttribute(at.name)) a.removeAttribute(at.name);
    for (const at of Array.from(b.attributes)) if (a.getAttribute(at.name) !== at.value) a.setAttribute(at.name, at.value);
    if (a.hasAttribute("data-since") || a.hasAttribute("data-until")) return;  // 秒の文字と棒は tick() が書く
    const fresh = Array.from(b.childNodes);
    let cur = a.firstChild;
    // 今の位置のもの（cur）と新しいもの（nb）が合わないときは、nb がこの先の今の画面にあるか、cur がこの先の新しい画面に
    // あるかを見て、近いほうに合わせる（消えた行は消し、増えた行は足し、その先の行はそのまま使う）
    const ahead = (from, want) => { let d = 1; for (let n = from; n; n = n.nextSibling, d++) if (sig(n) === want) return d; return 0; };
    fresh.forEach((nb, i) => {
      const want = sig(nb);
      let hit = null;
      while (cur && !hit) {
        if (sig(cur) === want) { hit = cur; cur = cur.nextSibling; break; }
        if (nb.nodeType !== 1) break;
        const inOld = ahead(cur.nextSibling, want);
        if (!inOld) break;
        if (cur.nodeType === 1) {
          const mine = sig(cur), inNew = fresh.slice(i + 1).findIndex(n => sig(n) === mine) + 1;
          if (inNew && inNew <= inOld) break;
        }
        const gone = cur; cur = cur.nextSibling; a.removeChild(gone);
      }
      if (!hit && nb.nodeType === 1 && nb.hasAttribute("data-key")) {  // 並びが変わった行は、作り直さずに動かす
        for (let n = cur; n; n = n.nextSibling) if (sig(n) === want) { hit = n; break; }
        if (hit) a.insertBefore(hit, cur);
      }
      if (hit) morph(hit, nb); else a.insertBefore(document.adoptNode(nb), cur);
    });
    while (cur) { const gone = cur; cur = cur.nextSibling; a.removeChild(gone); }
  };

  // 新しい画面に合わせる。スクロールの位置と、自分で選んだ日を戻す。
  // 一度も選んでいなければ新しい画面の今日に従い、選んだ日が新しい画面に無ければ（月が変わった）忘れて今日に従う
  const swap = next => {
    const y = window.scrollY, date = pickedDate;
    morph(main(), next);
    skew = Math.min(skew, skewOf(main()));
    let found = false;
    const radios = Array.from(document.querySelectorAll('input[name="cost-day"]'));
    if (date) for (const radio of radios) if (radio.dataset.date === date) { radio.checked = true; found = true; }
    if (!found) { pickedDate = ""; for (const radio of radios) radio.checked = radio.hasAttribute("checked"); }
    tick();
    if (window.scrollY !== y) window.scrollTo(0, y);
  };

  // 画面を読んで入れ替える。読み込みは同時に1本だけ。期限は、本文を読み切るまでを含めて10秒
  const refresh = async () => {
    if (loading) { again = true; return; }
    loading = true; again = false;
    clearTimeout(pageTimer); pageTimer = 0;
    const ctl = new AbortController(), limit = setTimeout(() => ctl.abort(), 10000);
    let ok = false;
    try {
      const res = await fetch(PAGE, {cache: "no-store", signal: ctl.signal});
      if (res.status !== 200 || !/^text\/html\b/i.test(res.headers.get("content-type") || "")) throw new Error("status");
      const next = new DOMParser().parseFromString(await res.text(), "text/html").querySelector("main[data-mark]");
      if (!next) throw new Error("main");
      swap(next);
      ok = true;
    } catch (e) {}
    clearTimeout(limit);
    loading = false;
    if (ok) {
      pageWait = 5;
      // 読んだ画面が、届いた中でいちばん新しい目印と同じなら追いついた。読んでいる間に次の知らせが来ていたら、
      // もう一度読む（追いつくまでは「自動更新」に戻さない）。どちらでもなければ、画面のほうが新しい（次の知らせで同じになる）。
      // 知らせが切れている間に読み終えた画面では、追いついたことにしない（手元の目印は切れる前のもの。
      // つなぎ直したあとに届いた目印と同じになるまで「再接続中」のままにする）
      if (lastMark === pageMark()) { if (sseOk) caughtUp(); else notBehind(); }
      else if (again) refresh();
      else notBehind();
    } else {
      notBehind();
      // 今の画面を残し、あいだをあけて読み直す。知らせのつながりは閉じない
      synced = false;
      pageTimer = setTimeout(refresh, pageWait * 1000);
      pageWait = Math.min(pageWait * 2, 60);
    }
    show();
  };

  const onMark = e => {
    lastMark = e.data; sseOk = true; decided = true; sseWait = 5;
    arm();
    if (lastMark === pageMark()) { caughtUp(); pageWait = 5; clearTimeout(pageTimer); pageTimer = 0; }
    else { behind(); if (!pageTimer) refresh(); }
    show();
  };
  const down = () => { notBehind(); sseOk = false; synced = false; decided = true; show(); };
  const retry = () => {
    down();
    if (es) { es.close(); es = null; }
    clearTimeout(watchdog); clearTimeout(sseTimer);
    sseTimer = setTimeout(guard(connect), sseWait * 1000);
    sseWait = Math.min(sseWait * 2, 60);
  };
  const arm = () => { clearTimeout(watchdog); watchdog = setTimeout(guard(retry), 40000); };
  const connect = () => {
    clearTimeout(sseTimer);
    if (es) es.close();
    const source = es = new EventSource(EVENTS);
    arm();
    source.addEventListener("mark", guard(e => { if (source === es) onMark(e); }));
    // CLOSED（503 など。ブラウザはつなぎ直さない）のときだけ作り直す。CONNECTING はブラウザが自分でつなぎ直している
    source.onerror = guard(() => { if (source !== es) return; down(); if (source.readyState === 2) retry(); });
  };
  document.addEventListener("visibilitychange", guard(() => {
    if (document.visibilityState !== "visible") return;
    sseWait = 5;
    connect();
    if (pageTimer) refresh();
  }));
  // 札を押したら、待ちの間隔を飛ばして今すぐ読み直す（知らせが切れていれば、つなぎ直しもする）。
  // 押したことが分かるように、0.5秒は「更新中…」と出す。そのあとは、いつもの条件で「自動更新」か「再接続中」に戻る
  const manual = () => {
    if (busy || !decided) return;
    busy = true; sseWait = 5; pageWait = 5;
    show();
    if (!sseOk) connect();
    Promise.all([refresh(), new Promise(done => setTimeout(done, 500))]).then(guard(() => { busy = false; show(); }));
  };
  document.addEventListener("click", guard(e => { if (e.target && e.target.closest && e.target.closest("#live")) manual(); }));
  connect();
} catch (e) { fallback(); }
})();"""


def script_hash(script: str) -> str:
    """CSP の script-src に書くハッシュ。<script> の中の文字そのもの（前後の空白も含む）から作る。"""
    return "'sha256-" + base64.b64encode(hashlib.sha256(script.encode("utf-8")).digest()).decode("ascii") + "'"


def build_csp(status_page_origin: str = "") -> str:
    """状態ページの CSP。origin があるときだけ、埋めた script のハッシュと、通信してよい2つの道（その道ちょうどだけ）を足す。"""
    if not status_page_origin:
        return _BASE_CSP
    return (f"{_BASE_CSP}; script-src {script_hash(STATUS_PAGE_SCRIPT)}; "
            f"connect-src {status_page_origin}{STATUS_EVENTS_PATH} {status_page_origin}{STATUS_PAGE_PATH}")

REJECT_REASON_NOT_YOUTUBE = "YouTube の動画 URL ではありません"

STATUS_LABELS = {
    "queued": "待ち",
    "processing": "処理中",
    "retry_wait": "やり直し待ち",
    "completed": "完了",
    "failed": "失敗で確定",
}


class _JobsRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    url: str | None = None
    urls: list[str] | None = None

    @model_validator(mode="after")
    def _exactly_one(self):
        if (self.url is None) == (self.urls is None):
            raise ValueError("url か urls のどちらか一方だけを送ってください")
        if self.urls is not None and not self.urls:
            raise ValueError("urls が空です")
        return self


class _BodyTooLarge(Exception):
    pass


async def _read_limited_body(request: Request) -> bytes:
    """Content-Length を信じず、実際に受け取った量で数える。1MB を超えたらそこで止める。"""
    received = bytearray()
    async for chunk in request.stream():
        received.extend(chunk)
        if len(received) > MAX_BODY_BYTES:
            raise _BodyTooLarge()
    return bytes(received)


def _error(status: int, message: str) -> JSONResponse:
    return JSONResponse(status_code=status, content={"detail": message})


def _job_view(job: Job) -> dict:
    return {
        "job_id": job.job_id,
        "video_id": job.video_id,
        "status": job.status,
        "failures": {
            "caption": job.caption_failures,
            "summary": job.summary_failures,
            "write": job.create_failures + job.finish_failures,
        },
        "document_url": job.document_url,
        "layout_failed": job.layout_failed,
        "last_error": job.last_error,
    }


def _split_urls(urls: list[str]) -> tuple[list[tuple[str, str]], list[dict]]:
    """URL を「受け付ける (動画ID, URL)」と「断る URL と理由」に分ける。"""
    refs: list[tuple[str, str]] = []
    rejected: list[dict] = []
    for url in urls:
        video_id = extract_video_id(url)
        if video_id is None:
            rejected.append({"url": url[:300], "reason": REJECT_REASON_NOT_YOUTUBE})
        else:
            refs.append((video_id, url))
    return refs, rejected


def _intake_message(single: bool, accepted: int, merged: int, rejected: int, queued: int) -> str:
    if single:
        if accepted:
            return f"受け付けました（待ち {queued}本）"
        return f"すでに受付済みです（待ち {queued}本）"
    message = f"受付 {accepted}本・重複で省略 {merged}本"
    if rejected:
        message += f"・受け付けられないURL {rejected}本"
    return message + f"（待ち {queued}本）"


class _SecurityHeadersMiddleware:
    """すべての応答に守りのヘッダを付ける（純粋な ASGI のミドルウェア）。

    BaseHTTPMiddleware は使わない：終わらない応答（知らせ）の途中の切断や取り消しを、内側の呼び出しへ素直に伝えないため。"""

    def __init__(self, app, headers: dict[str, str]):
        self.app = app
        self._headers = headers

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message):
            if message["type"] == "http.response.start":
                message.setdefault("headers", [])
                headers = MutableHeaders(scope=message)
                for name, value in self._headers.items():
                    headers[name] = value
                headers.setdefault("Cache-Control", "no-store")
            await send(message)

        await self.app(scope, receive, send_with_headers)


class _StatusSlots:
    """知らせの同時接続の枠。イベントループの上だけで増減する（await をまたがないので、ロックは要らない）。"""

    def __init__(self, limit: int):
        self.limit = limit
        self.active = 0

    def acquire(self) -> bool:
        if self.active >= self.limit:
            return False
        self.active += 1
        return True

    def release(self) -> None:
        self.active = max(0, self.active - 1)


def _mark_event(mark: str) -> bytes:
    return f"event: mark\ndata: {mark}\n\n".encode("ascii")


class _StatusEventStream(Response):
    """知らせ（Server-Sent Events）。載せるのは目印だけ（題名・費用・件数は載せない）。

    枠の取得と返却は、応答全体（ASGI の呼び出し全体）を囲む try/finally で行う。本文を流す関数の finally には頼らない：
    Starlette 0.46.2 では、応答が本文の生成関数に入る前に終わる場合があり、そのときは生成関数の finally が動かない
    （設計書001-2 §6-2「枠の戻し方」）。相手が切れたかは、送る側の失敗ではなく、確かめの間隔ごとに自分で確かめる
    （uvicorn は切断のあとの send を黙って捨てるため）。"""

    def __init__(self, slots: _StatusSlots, read_mark: Callable[[], str], shutting_down: threading.Event):
        super().__init__()
        self._slots = slots
        self._read_mark = read_mark  # 目印を読む（別スレッドで動かす同期の関数）
        self._shutting_down = shutting_down  # worker が止まり始めたら立つ（main.py のシグナルの受け取りが立てる）

    async def _wait_next_poll(self) -> bool:
        """次の確かめまで待つ。止まり始めたら、待たずに False を返す（短く区切って見る）。"""
        deadline = time.monotonic() + STATUS_EVENT_POLL_SECONDS
        while not self._shutting_down.is_set():
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return True
            await anyio.sleep(min(remaining, 0.2))
        return False

    async def __call__(self, scope, receive, send) -> None:
        if self._shutting_down.is_set():
            await _error(503, "worker が止まるところです。あとでつなぎ直してください")(scope, receive, send)
            return
        if not self._slots.acquire():
            await _error(503, f"知らせの接続が上限（{self._slots.limit}本）です。あとでつなぎ直してください")(
                scope, receive, send)
            return
        try:
            await self._serve(scope, receive, send)
        finally:
            self._slots.release()

    async def _serve(self, scope, receive, send) -> None:
        request = Request(scope, receive)
        if await request.is_disconnected():
            return
        try:
            mark = await run_in_threadpool(self._read_mark)
        except Exception:
            logger.warning("知らせの最初の目印を作れませんでした", exc_info=True)
            await _error(503, "いまは状態を読めません。あとでつなぎ直してください")(scope, receive, send)
            return
        await send({"type": "http.response.start", "status": 200, "headers": [
            (b"content-type", b"text/event-stream; charset=utf-8"),
            (b"cache-control", b"no-store"),
            (b"x-accel-buffering", b"no"),  # 途中の中継にためさせない合図
        ]})
        await send({"type": "http.response.body", "body": _mark_event(mark), "more_body": True})
        last_mark, last_sent = mark, time.monotonic()
        while True:
            # 止まり始めたら、自分で終わる（接続が開いたままだと、uvicorn は止まる時間を使い切るまで待ち、
            # 同じ猶予の中で処理中の受付まで打ち切ってしまう）
            if not await self._wait_next_poll() or await request.is_disconnected():
                break
            try:
                mark = await run_in_threadpool(self._read_mark)
            except Exception:
                logger.warning("知らせの目印を読めませんでした。次の確かめで読み直します", exc_info=True)
                continue
            now = time.monotonic()
            if mark != last_mark or now - last_sent >= STATUS_EVENT_KEEPALIVE_SECONDS:
                await send({"type": "http.response.body", "body": _mark_event(mark), "more_body": True})
                last_mark, last_sent = mark, now
        with contextlib.suppress(OSError, RuntimeError):
            await send({"type": "http.response.body", "body": b"", "more_body": False})


def create_app(store: JobStore, intake_api_key: str, jpy_per_usd: float,
               clock: Callable[[], datetime] | None = None, status_page_origin: str = "",
               lifespan=None, on_accept: Callable[[], None] | None = None) -> FastAPI:
    """on_accept は、新しい1本を受け付けたあとに呼ぶ（順番係を起こして、すぐ始めさせる。main.py）。
    status_page_origin が空なら、今までどおり（JavaScript なし・60秒ごとの読み直し・知らせの入口は無い）。
    lifespan は、アプリの終了処理（worker を止めるときに処理ループを止める。main.py）を渡すために使う。"""
    clock = clock or (lambda: datetime.now(timezone.utc))
    expected_key = intake_api_key.encode("utf-8")
    status_page_origin = validate_status_page_origin(status_page_origin)  # CSP に書くので、形が正しい値だけ通す
    live = bool(status_page_origin)
    app = FastAPI(title="YouTube Docs Worker", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan)
    app.state.status_event_slots = _StatusSlots(MAX_STATUS_STREAMS)
    app.state.shutting_down = threading.Event()
    app.add_middleware(_SecurityHeadersMiddleware,
                       headers={**SECURITY_HEADERS, "Content-Security-Policy": build_csp(status_page_origin)})

    @app.post("/api/v1/jobs")
    async def post_jobs(request: Request):
        # 鍵は本文を読む前に確かめる（鍵の無い大きな本文を読まない）
        given = request.headers.get("x-api-key", "").encode("utf-8")
        if not given or not hmac.compare_digest(given, expected_key):
            return _error(401, "鍵がないか、違います")
        try:
            raw = await _read_limited_body(request)
        except _BodyTooLarge:
            return _error(413, "本文が大きすぎます（1MB まで）")
        try:
            body = _JobsRequest.model_validate(json.loads(raw.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError, ValidationError, ValueError, TypeError):
            return _error(422, "本文の形が正しくありません。{\"url\": \"...\"} か {\"urls\": [...]} で送ってください")

        single = body.url is not None
        urls = [body.url] if single else list(body.urls or [])
        # URL の判定と SQLite への書き込みは別スレッドで行う（大きな一括受付の間も、状態ページなどの応答を止めない）
        refs, rejected = await run_in_threadpool(_split_urls, urls)
        if not refs:
            return JSONResponse(status_code=422, content={
                "detail": "YouTube の動画 URL が1つもありません", "rejected": rejected,
                "message": "受け付けられる YouTube の URL がありませんでした",
            })

        result = await run_in_threadpool(store.add_videos, refs, clock())
        # 止まり始めたあとは起こさない（受付は保存して 202 を返す。その1本は次の起動で処理する）
        if result.accepted and on_accept is not None and not app.state.shutting_down.is_set():
            on_accept()
        jobs = ([{**a, "merged": False} for a in result.accepted] + [{**m, "merged": True} for m in result.merged])
        logger.info("受付: 新規=%d まとめ=%d 断り=%d 待ち=%d",
                    len(result.accepted), len(result.merged), len(rejected), result.queued_count)
        return JSONResponse(status_code=202, content={
            "accepted_count": len(result.accepted),
            "merged_count": len(result.merged),
            "rejected": rejected,
            "queued_count": result.queued_count,
            "jobs": jobs,
            "message": _intake_message(single, len(result.accepted), len(result.merged), len(rejected),
                                       result.queued_count),
        })

    @app.get("/api/v1/jobs")
    def get_jobs(ids: str = ""):
        # 件数で切り捨てない。指定された ID は、すべて jobs か not_found のどちらかに入れる
        job_ids = list(dict.fromkeys(i.strip() for i in ids.split(",") if i.strip()))
        jobs = store.get_jobs(job_ids)
        found = {j.job_id for j in jobs}
        return {"jobs": [_job_view(j) for j in jobs], "not_found": [i for i in job_ids if i not in found]}

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    @app.get("/", response_class=HTMLResponse)
    def status_page(page: str = "1"):
        return HTMLResponse(render_status_page(store, jpy_per_usd, clock(), _page_number(page), live=live))

    if live:
        @app.get(STATUS_PAGE_PATH, response_class=HTMLResponse)
        def status_page_for_swap():
            """script が画面を入れ替えるために読む。`GET /` の1ページ目と同じ HTML（同じ描画の関数）を返す。
            `GET /` を script から読ませないのは、CSP の connect-src で道を `/` にすると、末尾が `/` の道は
            「その下の全部」に合ってしまい、`/healthz` などほかの道も読めるようになるため。"""
            return HTMLResponse(render_status_page(store, jpy_per_usd, clock(), 1, live=True))

        @app.get(STATUS_EVENTS_PATH)
        async def status_events():
            return _StatusEventStream(app.state.status_event_slots, lambda: store.change_mark(clock()),
                                      app.state.shutting_down)

    return app


def _page_number(page: str) -> int:
    """ページ番号。整数として読める値（半角の数字。先頭の + - は可）は、桁がいくつでも、ストック側で最初か最後の
    ページに収める（大きすぎる値は最後、0以下は最初）。それ以外（全角・上付きなどの数字、小数、文字）は1ページ目。
    どれも HTTP 200 で返す。int() に長い文字列を渡さないよう、桁数で大きさを決めてから変換する。"""
    if not re.fullmatch(r"[+-]?[0-9]+", page, flags=re.ASCII):
        return 1
    negative = page.startswith("-")
    digits = page.lstrip("+-").lstrip("0") or "0"
    if len(digits) > 9:
        return 0 if negative else 10**9
    return -int(digits) if negative else int(digits)


# --- 状態ページ ---

def _e(value) -> str:
    return html.escape("" if value is None else str(value), quote=True)


def _when(value: datetime | None) -> str:
    return value.astimezone(_JST).strftime("%m/%d %H:%M") if value else "—"


def _clock_time(value: datetime | None) -> str:
    return value.astimezone(_JST).strftime("%H:%M") if value else "—"


def _yen(usd: float, jpy_per_usd: float) -> str:
    """円の小数第1位まで。0より大きいのに丸めると 0.0円 になる額は「0.1円未満」と出す（使っていないように見せない）。"""
    yen = usd * jpy_per_usd
    if 0 < yen < 0.05:
        return "0.1円未満"
    return f"{yen:,.1f}円"


def _daily_chart(by_day: tuple[float, ...], month: int, today: int, now: datetime, jpy_per_usd: float) -> str:
    """今月の日ごとの費用の棒グラフ。JavaScript を使わず、HTML の選択ボタン（radio）と CSS だけで作る。
    棒をタップ・クリックするか、キーボードの矢印で選ぶと、その日の日付と額がグラフの上に出る（初めは今日）。
    費用が0の日は低い印にする。これからの日は選べない空の列にする。"""
    if not by_day:
        return ""
    peak = max(by_day) or 1.0
    days = len(by_day)
    radios, readouts, bars, rules = [], [], [], []
    for n, usd in enumerate(by_day, start=1):
        if n > today:
            bars.append('<span class="b"></span>')
            continue
        weekday = _WEEKDAYS[(now.astimezone(_JST).replace(day=n)).weekday()]
        text = f"{month}/{n}（{weekday}） {_yen(usd, jpy_per_usd)}"
        checked = " checked" if n == today else ""
        date = now.astimezone(_JST).replace(day=n).strftime("%Y-%m-%d")  # 画面を入れ替えたあと、同じ日を選び直すための目印
        radios.append(f'<input type="radio" name="cost-day" id="cd{n}" class="sr" data-date="{date}"{checked}>')
        readouts.append(f'<span class="r r{n}">{_e(text)}</span>')
        fill = ('<span class="fill zero"></span>' if usd <= 0
                else f'<span class="fill" style="height:max(3px,{100 * usd / peak:.1f}%)"></span>')
        bars.append(f'<label for="cd{n}" class="b b{n}">{fill}<span class="sr">{_e(text)}</span></label>')
        rules.append(f"#cd{n}:checked~.readout .r{n}{{display:inline}}"
                     f"#cd{n}:checked~.bars .b{n} .fill{{background:var(--fg)}}"
                     f"#cd{n}:focus-visible~.bars .b{n}{{outline:2px solid var(--accent);outline-offset:1px}}")
    ticks = (f'<span style="grid-column:1;justify-self:start">1日</span>'
             f'<span style="grid-column:15;justify-self:center">15日</span>'
             f'<span style="grid-column:{days};justify-self:end">{days}日</span>')
    columns = f"grid-template-columns:repeat({days},1fr)"
    return (f'<div class="daily" role="group" aria-label="{month}月の日ごとの費用（棒を選ぶとその日の額が出ます）">'
            f'<style>{"".join(rules)}</style>{"".join(radios)}'
            f'<p class="readout" aria-live="polite">{"".join(readouts)}</p>'
            f'<div class="bars" style="{columns}">{"".join(bars)}</div>'
            f'<div class="ticks" style="{columns}">{ticks}</div></div>')


def _doc_link(job: Job) -> str:
    title = _e(job.title or job.video_id)
    if job.document_id:
        # 保存した document ID から組み立てる（受け取った文字列をそのまま出さない）
        return f'<a href="{_e(job.document_url)}" rel="noreferrer noopener">{title}</a>'
    return title


# サムネイルは video_id から組み立てる（受け取った文字列や保存した URL をそのまま出さない）。読み込み先は CSP の img-src で i.ytimg.com だけに絞る
_VIDEO_ID_RE = re.compile(r"[A-Za-z0-9_-]{11}")


def _thumb(job: Job) -> str:
    if not _VIDEO_ID_RE.fullmatch(job.video_id or ""):
        return '<div class="thumb"></div>'
    return (f'<img class="thumb" src="https://i.ytimg.com/vi/{job.video_id}/mqdefault.jpg" alt="" '
            'loading="lazy" width="120" height="68">')


def _video_row(job: Job, title_html: str, meta_html: str) -> str:
    channel = f'<div class="channel">{_e(job.channel_name)}</div>' if job.channel_name else ""
    return (f'<div class="video">{_thumb(job)}<div class="body"><div class="title">{title_html}</div>'
            f'{channel}{meta_html}</div></div>')


_PAGE_CSS = """
html,body{max-width:100%;overflow-x:clip}
@supports not (overflow:clip){html,body{overflow-x:hidden}}
:root{--bg:#f7f7f5;--fg:#1d1d1f;--muted:#5f6368;--card:#fff;--line:#e3e3e0;--ok:#1a7f37;--warn:#b3261e;--accent:#0b57d0;--bar:#0b57d0;--ok-bg:#e6f4ea;--warn-bg:#fce8e6}
@media (prefers-color-scheme:dark){:root{--bg:#121212;--fg:#ececec;--muted:#a8a8a8;--card:#1e1e1e;--line:#333;--ok:#5fd17a;--warn:#ff8a80;--accent:#8ab4f8;--bar:#5b8def;--ok-bg:#1d3324;--warn-bg:#3a1f1c}}
*{box-sizing:border-box}
body{margin:0;padding:16px;background:var(--bg);color:var(--fg);font:16px/1.6 system-ui,-apple-system,"Hiragino Sans","Noto Sans JP",sans-serif;overflow-wrap:anywhere}
main{max-width:760px;margin:0 auto}
h1{font-size:1.35rem;margin:0 0 12px}
h2{font-size:1.1rem;margin:24px 0 8px}
.card{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:12px 14px;margin:8px 0}
.state-pause{color:var(--warn);font-weight:700}
.top{display:flex;align-items:center;justify-content:space-between;gap:8px;flex-wrap:wrap;margin:0 0 8px}
.top h1{margin:0}
.pill{display:inline-block;padding:2px 10px;border-radius:999px;font-size:.9rem;font-weight:700;white-space:nowrap}
.pill.ok{color:var(--ok);background:var(--ok-bg)}
.pill.pause{color:var(--warn);background:var(--warn-bg)}
.strip{display:grid;grid-template-columns:1fr 1fr;padding:0}
.strip .cell{display:flex;align-items:baseline;justify-content:space-between;gap:8px;padding:10px 14px}
.strip .cell+.cell{border-left:1px solid var(--line)}
.val{font-weight:700;font-size:1.1rem;font-variant-numeric:tabular-nums}
.cost .hero{font-size:2.4rem;font-weight:700;line-height:1.2;letter-spacing:-.01em;font-variant-numeric:tabular-nums;margin:2px 0 4px}
.cost .sub{display:flex;flex-wrap:wrap;gap:4px 16px;color:var(--muted);font-size:.95rem}
.cost .sub b{color:var(--fg);font-variant-numeric:tabular-nums}
.sr{position:absolute;width:1px;height:1px;margin:-1px;padding:0;overflow:hidden;clip:rect(0 0 0 0);white-space:nowrap;border:0}
.daily{position:relative;margin-top:12px}
.readout{margin:0 0 6px;min-height:1.6em;font-size:.95rem;font-variant-numeric:tabular-nums}
.readout .r{display:none}
.bars{display:grid;gap:2px;height:64px;border-bottom:1px solid var(--line)}
.bars .b{display:flex;flex-direction:column;justify-content:flex-end;height:100%;cursor:pointer;border-radius:3px}
.bars .fill{display:block;background:var(--bar);border-radius:2px 2px 0 0}
.bars .fill.zero{height:2px;background:var(--line);border-radius:1px}
.ticks{display:grid;margin-top:4px;color:var(--muted);font-size:.8rem;white-space:nowrap}
.label{color:var(--muted);font-size:.95rem}
ul.list{list-style:none;padding:0;margin:0}
ul.list li{background:var(--card);border:1px solid var(--line);border-radius:10px;padding:10px 14px;margin:6px 0}
.meta{color:var(--muted);font-size:.95rem}
.note{color:var(--warn);font-size:.95rem}
a{color:var(--accent);display:inline-block;padding:2px 0;min-height:24px}
.video{display:flex;gap:12px;align-items:flex-start}
.thumb{flex:0 0 120px;width:120px;height:68px;border-radius:6px;object-fit:cover;background:var(--line);display:block}
.body{min-width:0;flex:1}
.title{font-weight:600;line-height:1.45}
.title a{display:inline;padding:0}
.channel{color:var(--muted);font-size:.95rem;margin-top:2px}
.empty{color:var(--muted)}
ul.list li.day{background:none;border:0;padding:12px 2px 2px;margin:0;color:var(--muted);font-weight:700;font-size:.95rem}
.count{color:var(--muted);font-weight:400;font-size:.95rem}
.pager{display:flex;justify-content:space-between;align-items:center;gap:8px;margin:12px 0}
.pager a,.pager .off{display:inline-flex;align-items:center;min-height:44px;padding:0 14px;border:1px solid var(--line);border-radius:10px;background:var(--card);text-decoration:none}
.pager .off{color:var(--muted);opacity:.5}
.pos{color:var(--muted);font-size:.95rem}
.pills{display:flex;gap:6px;align-items:center;flex-wrap:wrap}
.live{font-size:.8rem;color:var(--muted);white-space:nowrap;display:inline-flex;align-items:center;gap:5px}
button.live{-webkit-appearance:none;appearance:none;background:none;border:0;font-family:inherit;line-height:inherit;min-height:44px;margin:-10px -8px -10px -4px;padding:0 8px;border-radius:10px;cursor:pointer;touch-action:manipulation;-webkit-tap-highlight-color:transparent;transition:opacity .15s,transform .15s}
button.live:active{opacity:.55;transform:scale(.96)}
button.live:focus-visible{outline:2px solid var(--accent);outline-offset:-6px}
@media (hover:hover){button.live:hover{color:var(--fg)}}
.live i{width:7px;height:7px;border-radius:50%;background:var(--ok);display:inline-block;box-sizing:border-box}
.live.wait{visibility:hidden}
.live.busy i{background:none;border:1.5px solid currentColor;border-top-color:transparent;animation:spin .7s linear infinite}
@keyframes spin{to{transform:rotate(360deg)}}
.live.on i{animation:beat 2s ease-out infinite}
.live.off{color:var(--warn)}
.live.off i{background:var(--warn)}
@keyframes beat{0%{box-shadow:0 0 0 0 color-mix(in srgb,var(--ok) 60%,transparent)}70%{box-shadow:0 0 0 6px transparent}100%{box-shadow:0 0 0 0 transparent}}
.progress{margin-top:12px;padding-top:12px;border-top:1px solid var(--line)}
.segs{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:8px}
.seg{display:flex;flex-direction:column;gap:6px;min-width:0}
.seg .track{position:relative;display:block;height:6px;border-radius:3px;background:var(--line);overflow:hidden}
.seg.done .track{background:var(--ok)}
.seg.now .track{background:color-mix(in srgb,var(--accent) 22%,transparent)}
.seg.now .track::after{content:"";position:absolute;top:0;bottom:0;left:0;width:45%;border-radius:3px;background:var(--accent);animation:slide 1.6s ease-in-out infinite}
@keyframes slide{0%{transform:translateX(-100%)}100%{transform:translateX(225%)}}
.seg .name{display:flex;flex-wrap:wrap;gap:0 4px;align-items:baseline;font-size:.9rem;color:var(--muted);white-space:nowrap}
.seg.done .name{color:var(--ok)}
.seg.failed .track{background:var(--warn)}
.seg.failed .name{color:var(--warn);font-weight:700}
.seg.skipped .track{background:repeating-linear-gradient(90deg,var(--line) 0 6px,transparent 6px 10px)}
.seg.now .name{color:var(--accent);font-weight:700}
.elapsed{font-variant-numeric:tabular-nums}
.next .head{font-weight:700}
.next .track{display:block;height:6px;margin:8px 0;border-radius:3px;background:color-mix(in srgb,var(--accent) 22%,transparent);overflow:hidden;position:relative}
.next .bar{display:block;height:100%;border-radius:3px;background:var(--accent);transition:width 1s linear}
.next .why{font-size:.85rem;color:var(--muted)}
.next .soon-text,.next.soon .count,.next.soon .bar{display:none}
.next.soon .soon-text{display:inline}
.next.soon .track::after{content:"";position:absolute;top:0;bottom:0;left:0;width:45%;border-radius:3px;background:var(--accent);animation:slide 1.6s ease-in-out infinite}
.pending-title{color:var(--muted);font-weight:600}
.progress .total{margin-top:8px;color:var(--muted);font-size:.9rem}
@media (prefers-reduced-motion:reduce){.live.on i,.live.busy i,.seg.now .track::after,.next.soon .track::after{animation:none;transform:none}.next .bar{transition:none}}
"""


_WEEKDAYS = "月火水木金土日"


def _day_label(value: datetime | None) -> str:
    if not value:
        return "日付なし"
    day = value.astimezone(_JST)
    return f"{day.month}/{day.day}（{_WEEKDAYS[day.weekday()]}）"


def _with_day_headings(jobs: list[Job], render) -> str:
    """日本時間の日付が変わるところに、日付の見出しを挟む。"""
    out, last = [], None
    for job in jobs:
        label = _day_label(job.completed_at)
        if label != last:
            out.append(f'<li class="day" data-key="day-{_e(label)}">{_e(label)}</li>')
            last = label
        out.append(render(job))
    return "".join(out)


def _pager(page: int, page_count: int) -> str:
    if page_count <= 1:
        return ""
    newer = (f'<a href="?page={page - 1}">← 新しい</a>' if page > 1 else '<span class="off">← 新しい</span>')
    older = (f'<a href="?page={page + 1}">古い →</a>' if page < page_count else '<span class="off">古い →</span>')
    return f'<nav class="pager">{newer}<span class="pos">{page} / {page_count} ページ</span>{older}</nav>'


def _elapsed_text(seconds: float) -> str:
    """経過時間の書き方（設計書001-2 §5-3）。埋める script の fmt と同じ形にする。"""
    s = max(0, int(seconds))
    if s >= 3600:
        return f"{s // 3600}時間{s % 3600 // 60}分"
    if s >= 60:
        return f"{s // 60}分{s % 60}秒"
    return f"{s}秒"


_STAGES = ((ProgressStage.CAPTION, "字幕"), (ProgressStage.SUMMARY, "要約"), (ProgressStage.DOCUMENT, "文書"))
# 終わった段階の印と、読み上げ用に添える見えない文字（設計書001-2 §5-4）
_STEP_MARKS = {StepResult.DONE: ("✓", ""), StepResult.FAILED: ("✕", "（失敗）"), StepResult.SKIPPED: ("－", "（省略）")}


def _stage_progress(progress: ProcessingProgress, now: datetime) -> str:
    """処理中の1本の段階（字幕 → 要約 → 文書）と経過時間。カードの横幅いっぱいに出す。秒はページの script が進める。"""
    def elapsed(since: datetime) -> str:
        text = _elapsed_text((now - since).total_seconds())
        return f'<span class="elapsed" data-since="{int(since.timestamp() * 1000)}">{text}</span>'

    current = [key for key, _ in _STAGES].index(progress.stage)
    results = (progress.caption_result, progress.summary_result)
    segments = []
    for i, (_, name) in enumerate(_STAGES):
        if i < current:
            state = results[i] if results[i] in _STEP_MARKS else StepResult.DONE
            mark, spoken = _STEP_MARKS[state]
            label = f'<span aria-hidden="true">{mark}</span>{name}'
            if spoken:
                label += f'<span class="sr">{spoken}</span>'
        elif i == current:
            state, label = "now", f"{name}中 {elapsed(progress.stage_started_at)}"
        else:
            state, label = "todo", name
        segments.append(f'<div class="seg {state}"><span class="track"></span><span class="name">{label}</span></div>')
    return (f'<div class="progress" role="group" aria-label="処理の段階"><div class="segs">{"".join(segments)}</div>'
            f'<div class="total">始めてから {elapsed(progress.started_at)}</div></div>')


def render_status_page(store: JobStore, jpy_per_usd: float, now: datetime, page: int = 1, live: bool = False) -> str:
    """状態ページの HTML。live なら（自動更新あり）、埋める script を `</main>` のあとに1つ置く。
    1ページ目だけ、`<main>` に目印（data-mark）を付けて自動更新の対象にする。script が動かないときのために、
    <noscript> の60秒ごとの読み直しを置く（設計書001-2 §6-2）。"""
    snap = store.status_snapshot(now, page)
    pause = snap.pause
    if pause.paused:
        pill = '<span class="pill pause">● 一時停止中</span>'
        state = (f'<p class="state-pause">{_e(pause.reason)}</p>'
                 f'<p class="meta">止まった時刻 {_e(_when(pause.paused_at))}・30分ごとに自動で確かめます</p>')
    else:
        pill = '<span class="pill ok">● 動作中</span>'
        state = ""

    processing = "<p class=\"empty\">なし</p>"
    if snap.processing:
        p = snap.processing
        # 題名が分かるまでは「題名を取得中…」と動画 ID を出す（題名の有無は段階と別。字幕が失敗しても分かることがある）
        if p.title:
            title, meta = _e(p.title), ""
        else:
            title = '<span class="pending-title">題名を取得中…</span>'
            meta = f'<div class="channel">{_e(p.video_id)}</div>'
        progress = _stage_progress(snap.processing_progress, now) if snap.processing_progress else ""
        processing = f'<div class="card" data-key="{_e(p.job_id)}">{_video_row(p, title, meta)}{progress}</div>'

    elif snap.queued_count and not pause.paused:
        # 処理中が無く、待ちがある：次の1本が始まるまでの残りを出す（止まっているように見せない）。
        # 始まるのは、その1本が始められる時刻（一時的な失敗のあとの待ちなど）と、字幕 API を次に呼んでよい時刻
        # （字幕をまだ取っていない1本だけ）の、遅いほう。順番係はその時刻に起きる。どちらも過ぎていれば「まもなく」
        start_at = snap.next_queued_ready_at or now
        allowed = snap.caption_next_allowed_at
        by_caption = bool(allowed and not snap.next_queued_has_caption and allowed >= start_at)
        if by_caption:
            start_at = allowed
        left = (start_at - now).total_seconds()
        why = "字幕の取得は1分に1回です" if by_caption else "うまくいかなかったので、時間をあけてもう一度試します"
        if left > 0:
            until = int(start_at.timestamp() * 1000)
            width = min(100.0, max(0.0, 100 - left / 0.6))
            processing = (f'<div class="card next" role="status"><div class="head">'
                          f'<span class="count">次の1本まで あと <span class="elapsed" data-until="{until}">'
                          f'{_elapsed_text(math.ceil(left))}</span></span>'
                          f'<span class="soon-text">まもなく始まります</span></div>'
                          f'<span class="track"><span class="bar" data-until="{until}" style="width:{width:.1f}%"></span></span>'
                          f'<div class="why">{why}</div></div>')
        else:
            processing = ('<div class="card next soon" role="status"><div class="head">'
                          '<span class="soon-text">まもなく始まります</span></div>'
                          '<span class="track"></span></div>')

    def completed_item(job: Job) -> str:
        record = job.processing_record or {}
        seconds = record.get("summary_seconds", job.summary_seconds)
        cost = record.get("cost_usd", job.cost_usd) or 0.0
        parts = [_e(_clock_time(job.completed_at))]  # 日付は上の見出しに出す
        if seconds is not None:
            parts.append(f"{float(seconds):.0f}秒")
        parts.append(_e(_yen(float(cost), jpy_per_usd)))
        note = '<div class="note">書式の設定に失敗</div>' if job.layout_failed else ""
        meta = f'<div class="meta">{"・".join(parts)}</div>{note}'
        return f'<li data-key="{_e(job.job_id)}">{_video_row(job, _doc_link(job), meta)}</li>'

    def failed_item(job: Job) -> str:
        reason = _e(job.final_reason if job.document_missing else reason_label(job.final_reason))
        if job.document_missing:
            title = _e(job.title or job.video_id)
        else:
            title = _doc_link(job)
        note = '<div class="note">書式の設定に失敗</div>' if job.layout_failed else ""
        # 失敗でも、要約にかかった時間（測っていなければ —）と、記録済みの試行の費用の合計を出す
        seconds = job.summary_seconds
        parts = [_e(_clock_time(job.completed_at)), f"{float(seconds):.0f}秒" if seconds is not None else "—",
                 _e(_yen(snap.failed_cost_usd.get(job.job_id, 0.0), jpy_per_usd))]
        meta = f'<div class="meta">{"・".join(parts)}・理由：{reason}</div>{note}'
        return f'<li data-key="{_e(job.job_id)}">{_video_row(job, title, meta)}</li>'

    completed = (_with_day_headings(snap.recent_completed, completed_item)
                 or '<li class="empty">まだありません</li>')
    failed = _with_day_headings(snap.failed, failed_item) or '<li class="empty">ありません</li>'
    pager = _pager(snap.page, snap.page_count)
    # 自動の読み直しは1ページ目だけ（古いページを見ている途中で画面が戻らないように）
    first_page = snap.page == 1
    if live:
        # 自動更新は script が行う。JavaScript が無効のときだけ、60秒ごとに / を読み直す
        refresh = '<noscript><meta http-equiv="refresh" content="60;url=/"></noscript>' if first_page else ""
        refresh_note = "変化があればすぐ画面が変わります。「自動更新」を押すと、今すぐ読み直します。" if first_page else ""
        badge = ('<button type="button" id="live" class="live wait" title="今すぐ読み直す"><i></i>'
                 '<span id="live-text">自動更新</span></button>'
                 if first_page else "")
        pills = f'<span class="pills">{pill}{badge}</span>'
        # script は、画面を合わせるたびに <main> の時刻と目印も新しい値に書き換える。目印は1ページ目だけ
        main_attrs = (f' data-now="{int(now.timestamp() * 1000)}"'
                      + (f' data-mark="{_e(snap.change_mark)}"' if first_page else ""))
        script = f"<script>{STATUS_PAGE_SCRIPT}</script>"
    else:
        refresh = '<meta http-equiv="refresh" content="60">' if first_page else ""
        refresh_note = "60秒ごとに自動で読み直します。" if first_page else ""
        pills, main_attrs, script = pill, "", ""

    return f"""<!DOCTYPE html>
<html lang="ja"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
{refresh}
<title>YouTube要約ワーカー</title>
<style>{_PAGE_CSS}</style></head>
<body><main{main_attrs}>
<header class="top"><h1>YouTube要約ワーカー</h1>{pills}</header>
{state}
<div class="card strip">
<div class="cell"><span class="label">待ち</span><span class="val">{snap.queued_count}本</span></div>
<div class="cell"><span class="label">やり直し待ち</span><span class="val">{snap.retry_wait_count}本</span></div>
</div>
<section class="card cost">
<div class="label">今月の費用（{snap.month}月）</div>
<div class="hero">{_e(_yen(snap.cost_month_usd, jpy_per_usd))}</div>
<div class="sub"><span>今日 <b>{_e(_yen(snap.cost_today_usd, jpy_per_usd))}</b></span><span>先月（{snap.last_month}月）<b>{_e(_yen(snap.cost_last_month_usd, jpy_per_usd))}</b></span></div>
{_daily_chart(snap.cost_by_day, snap.month, now.astimezone(_JST).day, now, jpy_per_usd)}
</section>
<h2>処理中</h2>
{processing}
<h2>完了 <span class="count">{snap.completed_total}本</span></h2>
<ul class="list">{completed}</ul>
{pager}
<h2>失敗で確定</h2>
<ul class="list">{failed}</ul>
<p class="meta">{refresh_note}表示 {_e(_when(now))}（日本時間）</p>
</main>{script}</body></html>"""
