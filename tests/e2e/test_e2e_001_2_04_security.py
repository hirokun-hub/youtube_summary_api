"""E2E-04（設計書001-2 変わること 4）：安全の守りが、新しい動きの分まで効いている。

実行環境：ローカル。一時 DB の上で本物の create_app を 127.0.0.1 で動かし、共有ブラウザの自分のタブで開く。お金はかからない。
  .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_001_2_04_security.py -s
"""

import json
import re
import time
import urllib.error
import urllib.request

import pytest

from tests.e2e._browser import BADGE_ON, MAIN_TEXT, Browser
from tests.e2e._status_page_server import INTAKE_KEY, StatusPageServer, free_port

pytestmark = pytest.mark.e2e

EVENTS = "/api/v1/status/events"
EVIL_SCRIPT = "<script>window.__pwned=1</script>"
EVIL_IMG = '<img src=x onerror="window.__pwned=2">'
MARK_EVENT = re.compile(rb"event: mark\ndata: [0-9a-f]{16}\n\n")


def _read_event(stream) -> bytes:
    block = b""
    while not block.endswith(b"\n\n"):
        line = stream.readline()
        assert line, "知らせが途中で閉じました"
        block += line
    return block


def _open_stream(origin: str):
    stream = urllib.request.urlopen(f"{origin}{EVENTS}", timeout=30)
    return stream, _read_event(stream)


def test_e2e_04_security_guards_cover_the_new_behaviour():
    with StatusPageServer() as server, Browser() as browser:
        # --- 題名に仕込まれた命令は動かない。文字としてそのまま見える ---
        server.complete_new(EVIL_SCRIPT)
        server.accept()
        job_id = server.claim()
        server.save_caption(job_id, EVIL_IMG, channel='"><script>window.__pwned=3</script>')
        browser.open(f"{server.origin}/")
        browser.wait_for(BADGE_ON, 10, "題名の横が「自動更新」")
        text = browser.js(MAIN_TEXT)
        assert EVIL_SCRIPT in text and EVIL_IMG in text and "window.__pwned=3" in text
        assert browser.js("typeof window.__pwned") == "undefined"
        # 画面の入れ替え（script が <main> 内の変わった箇所を更新する）を通っても動かない
        server.save_summary(job_id)
        browser.wait_for('document.querySelector("h2 + .card").innerText.includes("文書中")', 5, "画面が入れ替わる")
        server.finish(job_id)
        browser.wait_for('document.querySelector("h2 + .empty") !== null', 5, "画面が入れ替わる（完了）")
        text = browser.js(MAIN_TEXT)
        assert EVIL_SCRIPT in text and EVIL_IMG in text
        assert browser.js("typeof window.__pwned") == "undefined"
        assert browser.js('document.querySelectorAll("main script, main img[onerror], main [onclick]").length') == 0
        assert browser.js('document.querySelectorAll("script").length') == 1  # 動いてよい script は、埋めた1つだけ

        # --- ページからの通信は、決めた2つの道だけ。ほかは CSP が止める ---
        other = f"http://127.0.0.1:{free_port()}{EVENTS}"
        browser.js('(window.__csp = [], document.addEventListener("securitypolicyviolation",'
                   ' e => window.__csp.push([e.effectiveDirective, e.blockedURI])), true)')
        # 許された道は読める（比べるための対照）
        browser.js('(window.__fetch = {}, fetch("/api/v1/status/page").then(r => window.__fetch.page = r.status,'
                   ' e => window.__fetch.page = "blocked"), fetch("/healthz").then(r => window.__fetch.healthz = r.status,'
                   ' e => window.__fetch.healthz = "blocked"), fetch("/").then(r => window.__fetch.root = r.status,'
                   ' e => window.__fetch.root = "blocked"), fetch("/api/v1/jobs?ids=x").then(r => window.__fetch.jobs = r.status,'
                   ' e => window.__fetch.jobs = "blocked"), true)')
        browser.js(f'(window.__es = new EventSource({json.dumps(other)}), window.__es.onerror = () => window.__esError = true, true)')
        browser.wait_for("Object.keys(window.__fetch).length === 4 && window.__esError === true", 5, "通信の結果がそろう")
        assert browser.js("window.__fetch") == {"page": 200, "healthz": "blocked", "root": "blocked", "jobs": "blocked"}
        assert browser.js("window.__es.readyState") == 2  # 別の住所への EventSource は、つながらずに閉じる
        violations = browser.js("window.__csp")
        blocked = {uri for directive, uri in violations if directive == "connect-src"}
        assert {f"{server.origin}/healthz", f"{server.origin}/", f"{server.origin}/api/v1/jobs", other} <= \
            {uri.split("?")[0] for uri in blocked}, violations
        assert "Content Security Policy" in browser.console()  # コンソールにも CSP の違反が出る
        # 属性の命令（onclick）も、script の中から足した script も動かない
        browser.js('(() => { const b = document.createElement("button"); b.setAttribute("onclick", "window.__pwned=4");'
                   ' document.body.appendChild(b); b.click(); const s = document.createElement("script");'
                   ' s.textContent = "window.__pwned=5"; document.body.appendChild(s); return true; })()')
        assert browser.js("typeof window.__pwned") == "undefined"

        # --- 知らせの中身は目印だけ（題名や費用は載せない） ---
        stream, first = _open_stream(server.origin)
        events = [first]
        server.accept()
        events.append(_read_event(stream))
        server.pause("知らせに載せてはいけない理由の文字")
        events.append(_read_event(stream))
        server.resume()
        events.append(_read_event(stream))
        for event in events:
            assert MARK_EVENT.fullmatch(event), event
        assert len(set(events)) == 4  # 変化のたびに、別の目印
        stream.close()

        # --- 同時接続は10本まで。11本目は断り、その間も状態ページと受付は答える ---
        deadline = time.monotonic() + 5
        while server.slots_active != 1 and time.monotonic() < deadline:  # ブラウザの1本だけが残るのを待つ
            time.sleep(0.1)
        assert server.slots_active == 1
        streams = [_open_stream(server.origin)[0] for _ in range(9)]
        assert server.slots_active == 10
        with pytest.raises(urllib.error.HTTPError) as refused:
            urllib.request.urlopen(f"{server.origin}{EVENTS}", timeout=10)
        assert refused.value.code == 503
        assert refused.value.headers["content-type"].startswith("application/json")
        assert "上限" in json.loads(refused.value.read())["detail"]
        assert urllib.request.urlopen(f"{server.origin}/", timeout=10).status == 200
        request = urllib.request.Request(
            f"{server.origin}/api/v1/jobs", data=json.dumps({"url": "https://youtu.be/dQw4w9WgXcQ"}).encode(),
            headers={"X-API-KEY": INTAKE_KEY, "Content-Type": "application/json"})
        assert urllib.request.urlopen(request, timeout=10).status == 202
        # 満枠の間も、開いているページは受付の変化を受け取る
        browser.wait_for('document.querySelector(".strip .val").textContent === "2本"', 5, "満枠の間も画面が変わる")

        # 1本閉じると、5秒以内に11本目がつながる。切断から枠が戻るまでの時間を測る
        streams.pop().close()
        closed = time.monotonic()
        while server.slots_active == 10 and time.monotonic() - closed < 5:
            time.sleep(0.02)
        slot_back = time.monotonic() - closed
        assert server.slots_active == 9, "5秒待っても枠が戻りませんでした"
        late, event = _open_stream(server.origin)
        connected = time.monotonic() - closed
        assert MARK_EVENT.fullmatch(event) and connected <= 5
        print(f"\n[E2E-04 実測] 切断から枠が戻るまで {slot_back:.2f}秒・11本目がつながるまで {connected:.2f}秒")
        for s in streams + [late]:
            s.close()
