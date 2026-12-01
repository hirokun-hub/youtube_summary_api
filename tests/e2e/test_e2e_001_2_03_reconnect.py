"""E2E-03（設計書001-2 変わること 3）：通信が切れても、画面が壊れずに戻る。

実行環境：ローカル。一時 DB の上で本物の create_app を 127.0.0.1 で動かし、共有ブラウザの自分のタブで開く。お金はかからない。
  .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_001_2_03_reconnect.py -s
最後の「止め方」だけは、本物の起動口（python -m docs_worker.main）を一時 DB と偽の秘密で動かす（処理ループは待つだけで、外部は呼ばない）。
"""

import os
import signal
import subprocess
import sys
import time
import urllib.request
from datetime import datetime, timezone

import pytest

from docs_worker.job_store import JobStore
from docs_worker.settings import SECRET_NAMES
from tests.e2e._browser import BADGE_OFF, BADGE_ON, MAIN_TEXT, Browser, has_text
from tests.e2e._status_page_server import StatusPageServer, free_port

pytestmark = pytest.mark.e2e

EVENTS = "/api/v1/status/events"
TITLE_OK = 'document.title === "YouTube要約ワーカー" && document.querySelector("main h1") !== null'


def _open_streams(origin: str, count: int) -> list:
    streams = []
    for _ in range(count):
        stream = urllib.request.urlopen(f"{origin}{EVENTS}", timeout=10)
        assert stream.readline().startswith(b"event: mark")
        streams.append(stream)
    return streams


def _wait(condition, timeout: float, what: str) -> float:
    started = time.monotonic()
    while time.monotonic() - started < timeout:
        if condition():
            return time.monotonic() - started
        time.sleep(0.1)
    raise AssertionError(f"{timeout:.0f}秒待っても「{what}」になりませんでした")


def test_e2e_03_reconnects_without_breaking_the_screen():
    measured = {}
    with StatusPageServer() as server, Browser() as browser:
        server.complete_new("はじめからある完了")
        server.accept()
        job_id = server.claim()
        server.save_caption(job_id, "止めている間に完了する動画")
        browser.open(f"{server.origin}/")
        browser.wait_for(BADGE_ON, 10, "題名の横が「自動更新」")
        browser.js("(window.__e2eKeep = 1)")

        # --- 札を押す（「自動更新」のとき）：今すぐ画面を読み直す。押した直後は「更新中…」、終わったら「自動更新」に戻る ---
        assert browser.js('document.getElementById("live").tagName') == "BUTTON"
        browser.js('(window.__sawBusy = false, window.__watch = setInterval(() => {'
                   ' if (document.getElementById("live").className === "live busy" &&'
                   ' document.getElementById("live-text").textContent === "更新中…") window.__sawBusy = true; }, 20), true)')
        page_before = server.faults.page_requests
        browser.js('(document.getElementById("live").click(), document.getElementById("live").click(), true)')  # 続けて2回押しても1回
        _wait(lambda: server.faults.page_requests == page_before + 1, 3, "押したら画面を読みに来る")
        measured["札を押してから「自動更新」に戻るまで"] = browser.wait_for(BADGE_ON, 3, "読み終わったら「自動更新」")
        assert browser.js("window.__sawBusy") is True, "押した直後に「更新中…」が出ませんでした"
        time.sleep(1)
        assert server.faults.page_requests == page_before + 1 and browser.js("window.__e2eKeep") == 1
        browser.js("(clearInterval(window.__watch), true)")

        # --- サーバーを止める：10秒以内に「再接続中」。最後の表示が残り、エラー画面にならない ---
        server.stop()
        measured["サーバーを止めてから「再接続中」まで"] = browser.wait_for(BADGE_OFF, 10, "再接続中")
        text = browser.js(MAIN_TEXT)
        assert "要約中" in text and "止めている間に完了する動画" in text and "はじめからある完了" in text
        assert browser.js(TITLE_OK) is True and browser.js("window.__e2eKeep") == 1

        # --- 止めている間に完了を1本書き、動かし直す：60秒以内に「自動更新」に戻り、書いた1本が一覧に出る ---
        server.save_summary(job_id)
        server.finish(job_id)
        time.sleep(4)
        assert browser.js(BADGE_OFF) is True
        server.start()
        measured["動かし直してから最新になるまで"] = browser.wait_for(
            f'{BADGE_ON} && document.querySelector("ul.list").innerText.includes("止めている間に完了する動画")',
            60, "自動更新に戻り、止めている間の完了が出る")
        assert browser.js('document.querySelector("h2 + .empty") !== null') is True
        assert browser.js("window.__e2eKeep") == 1, "ページそのものが読み直されました"

        # --- 知らせの入口が 503（枠がいっぱい）：ページは開けて「再接続中」。枠が空いたら戻る ---
        browser.goto("about:blank")
        _wait(lambda: server.slots_active == 0, 5, "ブラウザの知らせの枠が戻る")
        streams = _open_streams(server.origin, 10)
        events_before = server.faults.requests_by_path.get(EVENTS, 0)
        browser.goto(f"{server.origin}/")
        browser.wait_for(BADGE_OFF, 10, "枠がいっぱいの間は「再接続中」")
        assert browser.js(TITLE_OK) is True and "はじめからある完了" in browser.js(MAIN_TEXT)

        # --- visibilitychange：待ちの間隔を飛ばして、すぐつなぎ直す ---
        # 断られるたびに、つなぎ直しまでの間隔が 5秒 → 10秒 → 20秒 と延びる。3回断られた直後（次は20秒後）に枠を空け、
        # ページが見える状態になった合図を出すと、20秒を待たずに戻る
        _wait(lambda: server.faults.requests_by_path.get(EVENTS, 0) >= events_before + 3, 25, "3回断られる")
        for stream in streams:
            stream.close()
        _wait(lambda: server.slots_active == 0, 5, "枠が空く")
        assert browser.js(BADGE_OFF) is True  # 枠が空いても、次のつなぎ直しまでは「再接続中」のまま
        browser.js('document.dispatchEvent(new Event("visibilitychange"))')
        measured["visibilitychange から「自動更新」まで"] = browser.wait_for(BADGE_ON, 4, "すぐつなぎ直して「自動更新」")
        assert server.faults.requests_by_path.get(EVENTS, 0) == events_before + 4

        # --- 札を押す（「再接続中」のとき）：待ちの間隔を飛ばして、すぐつなぎ直す ---
        browser.goto("about:blank")
        _wait(lambda: server.slots_active == 0, 5, "ブラウザの知らせの枠が戻る")
        streams = _open_streams(server.origin, 10)
        events_before = server.faults.requests_by_path.get(EVENTS, 0)
        browser.goto(f"{server.origin}/")
        browser.wait_for(BADGE_OFF, 10, "枠がいっぱいの間は「再接続中」")
        _wait(lambda: server.faults.requests_by_path.get(EVENTS, 0) >= events_before + 3, 25, "3回断られる")
        for stream in streams:
            stream.close()
        _wait(lambda: server.slots_active == 0, 5, "枠が空く")
        assert browser.js(BADGE_OFF) is True
        browser.js('(document.getElementById("live").click(), true)')
        measured["「再接続中」の札を押してから「自動更新」まで"] = browser.wait_for(BADGE_ON, 4, "押したらすぐ戻る")
        assert server.faults.requests_by_path.get(EVENTS, 0) == events_before + 4

        # --- 枠がいっぱいのまま待っても、間隔をあけたつなぎ直しで戻る（合図なし） ---
        browser.goto("about:blank")
        _wait(lambda: server.slots_active == 0, 5, "ブラウザの知らせの枠が戻る")
        streams = _open_streams(server.origin, 10)
        browser.goto(f"{server.origin}/")
        browser.wait_for(BADGE_OFF, 10, "枠がいっぱいの間は「再接続中」")
        for stream in streams:
            stream.close()
        measured["枠が空いてから自分で戻るまで"] = browser.wait_for(BADGE_ON, 30, "枠が空いたら自分で戻る")
        browser.js("(window.__e2eKeep = 1)")

        # --- 最初の知らせが届くまでは「自動更新」と出さない（実装レビュー youtube:8 の指摘2） ---
        browser.goto("about:blank")
        _wait(lambda: server.slots_active == 0, 5, "ブラウザの知らせの枠が戻る")
        server.faults.hold_events = True  # 知らせの入口が返事を始めない（つながりかけのまま）
        browser.goto(f"{server.origin}/")
        time.sleep(1.5)
        assert browser.js('document.getElementById("live").className') == "live wait"
        assert browser.js('getComputedStyle(document.getElementById("live")).visibility') == "hidden"
        browser.wait_for(BADGE_OFF, 6, "5秒たっても届かなければ「再接続中」")
        server.faults.hold_events = False
        browser.wait_for(BADGE_ON, 5, "知らせが届いたら「自動更新」")
        browser.js("(window.__e2eKeep = 1)")

        # --- 知らせが届いた直後の、画面の読み込みだけが失敗する（502 を1回）：前の表示のまま「再接続中」→ 次の読み直しで戻る ---
        server.faults.fail_next = 1
        page_before = server.faults.page_requests
        server.complete_new("502 のあとに出る動画")
        browser.wait_for(BADGE_OFF, 6, "画面の読み込みが失敗したら「再接続中」")
        assert server.faults.page_requests == page_before + 1
        assert not browser.js(has_text("502 のあとに出る動画")) and "はじめからある完了" in browser.js(MAIN_TEXT)
        assert browser.js(TITLE_OK) is True, "エラーの表示に置き換わりました"
        measured["502 のあと、次の読み直しで戻るまで"] = browser.wait_for(
            f'{BADGE_ON} && {has_text("502 のあとに出る動画")}', 10, "次の読み直しで最新になり「自動更新」")
        assert server.faults.page_requests == page_before + 2 and browser.js("window.__e2eKeep") == 1

        # --- 読み直しの途中で次の知らせが届く：届いた中でいちばん新しい画面に追いつくまで「自動更新」に戻さない（同じ指摘） ---
        browser.js('(window.__greenWhileStale = false, setInterval(() => { const t = document.querySelector("main").innerText;'
                   ' if (t.includes("復旧の途中の1本目") && !t.includes("復旧の途中の2本目") &&'
                   ' document.getElementById("live").className === "live on") window.__greenWhileStale = true; }, 20), true)')
        server.faults.fail_next = 1
        page_before = server.faults.page_requests
        server.complete_new("復旧の途中の1本目")
        browser.wait_for(BADGE_OFF, 6, "画面の読み込みが失敗したら「再接続中」")
        server.faults.delay_next = 3.0  # 次の読み直しは、画面を作ってから3秒遅れて届く
        _wait(lambda: server.faults.page_requests == page_before + 2, 8, "読み直しが始まる")
        server.complete_new("復旧の途中の2本目")  # 読み直しの途中で、次の知らせが届く
        browser.wait_for(has_text("復旧の途中の1本目"), 6, "遅れて届いた（1本目までの）画面が出る")
        browser.wait_for(f'{BADGE_ON} && {has_text("復旧の途中の2本目")}', 8, "2本目まで追いついてから「自動更新」")
        assert browser.js("window.__greenWhileStale") is False, "古い画面のまま「自動更新」に戻りました"
        assert server.faults.page_requests == page_before + 3

        # --- 知らせが切れている間に読み終えた画面では「自動更新」に戻さない（2回目の再レビュー youtube:8） ---
        # 切れる前に始めた読み込みが、切れている間に終わる。つなぎ直したあとの最初の目印は、その画面より新しい。
        # その新しい画面（3秒遅れて届く）が出るまで「再接続中」のまま。変化は、書き込み1回で済む受付（待ちの本数）で起こす
        browser.wait_for(BADGE_ON, 5, "自動更新")
        waiting = 'document.querySelector(".strip .val").textContent'
        count = int(browser.js(waiting).rstrip("本"))
        browser.js('(window.__greenWhileStale = false, window.__watch = setInterval(() => {'
                   f' if ({waiting} === "{count + 1}本" && document.getElementById("live").className === "live on")'
                   ' window.__greenWhileStale = true; }, 20), true)')
        server.faults.delay_next = 3.0
        page_before = server.faults.page_requests
        server.accept()
        _wait(lambda: server.faults.page_requests == page_before + 1, 5, "画面を読みに来る")
        server.faults.hold_events = True  # つなぎ直しは、返事を待たせておく（エラーにしない）
        server.faults.drop_events()       # 知らせだけを切る（画面の入口は生きたまま）
        browser.wait_for(BADGE_OFF, 5, "知らせが切れたら「再接続中」")
        server.accept()  # 切れている間の変化
        # つなぎ直しが待たされている間は、外からの問い合わせが遅くなるので、長めに待つ
        browser.wait_for(f'{waiting} === "{count + 1}本"', 20, "切れている間に、1本目までの画面が届く")
        assert browser.js(BADGE_OFF) is True and server.faults.page_requests == page_before + 1
        server.faults.delay_next = 3.0  # つなぎ直したあとの読み込みも、3秒遅れて届く
        server.faults.hold_events = False  # 知らせが戻る。最初の目印は、いまの画面より新しい
        _wait(lambda: server.faults.page_requests == page_before + 2, 5, "つなぎ直して、新しい目印で画面を読みに来る")
        browser.wait_for(f'{BADGE_ON} && {waiting} === "{count + 2}本"', 20, "2本目まで追いついてから「自動更新」")
        # 判定は、ページの中で20ミリ秒ごとに見張った結果で行う（外からの問い合わせは、1回に数秒かかることがある）
        assert browser.js("window.__greenWhileStale") is False, "知らせが戻った直後、古い画面のまま「自動更新」に戻りました"
        assert browser.js("window.__e2eKeep") == 1
        browser.js("(clearInterval(window.__watch), true)")

        # --- 画面がなかなか届かない：2秒は「自動更新」のまま待ち、それでも古い画面のままなら「再接続中」（再レビュー youtube:8 の指摘2） ---
        browser.js('(window.__offAt = 0, window.__onAt = 0, window.__watch = setInterval(() => {'
                   ' const off = document.getElementById("live").className === "live off";'
                   ' if (!window.__offAt && off) window.__offAt = Date.now();'
                   ' if (window.__offAt && !window.__onAt && !off) window.__onAt = Date.now(); }, 20), true)')
        server.faults.delay_next = 4.0
        page_before = server.faults.page_requests
        server.complete_new("なかなか届かない画面の動画")
        _wait(lambda: server.faults.page_requests == page_before + 1, 5, "画面を読みに来る")
        browser.wait_for(f'{BADGE_ON} && {has_text("なかなか届かない画面の動画")}', 8, "届いたら最新になり「自動更新」")
        slow = browser.js("[window.__offAt, window.__onAt]")
        measured["新しい目印が届いてから、古い画面のまま「再接続中」になるまで"] = slow[0] / 1000 - server.faults.last_page_request_at
        assert 1.5 <= measured["新しい目印が届いてから、古い画面のまま「再接続中」になるまで"] <= 2.6, measured
        assert 3.5 <= slow[1] / 1000 - server.faults.last_page_request_at <= 5.0, slow  # 画面が届いたら（4秒後）戻る
        browser.js("(clearInterval(window.__watch), true)")
        # すぐ届く画面では、札は「自動更新」のまま（変化のたびに赤くならない）
        browser.js('(window.__everOff = false, window.__watch = setInterval(() => {'
                   ' if (document.getElementById("live").className !== "live on") window.__everOff = true; }, 20), true)')
        for n in range(3):
            server.complete_new(f"すぐ届く画面の動画 {n + 1}")
            browser.wait_for(has_text(f"すぐ届く画面の動画 {n + 1}"), 5, "すぐ最新になる")
        assert browser.js("window.__everOff") is False, "すぐ届く画面なのに、札が「自動更新」でなくなりました"
        browser.js("(clearInterval(window.__watch), true)")

        # --- 画面の読み込みの本文が途中で止まる：10秒（＋1秒）で打ち切る。その間も、生存確認が届いても「自動更新」に戻らない ---
        server.faults.stall = True
        page_before = server.faults.page_requests
        server.complete_new("本文が止まったあとに出る動画")
        _wait(lambda: server.faults.page_requests == page_before + 1, 5, "画面を読みに来る")
        browser.wait_for(BADGE_OFF, 4, "古い画面のまま2秒たったら「再接続中」")
        # 打ち切りは10秒。打ち切ったあと5秒あけて読み直すので、次に読みに来るのは約15秒後（札は先に赤くなるので、読みに来た時刻で測る）
        _wait(lambda: server.faults.page_requests == page_before + 2, 20, "打ち切って、読み直しに来る")
        times = server.faults.page_request_times
        measured["本文が止まってから打ち切るまで"] = times[-1] - times[-2] - 5.0
        assert 9.5 <= measured["本文が止まってから打ち切るまで"] <= 11.0, measured  # 10秒（＋1秒）以内
        assert not browser.js(has_text("本文が止まったあとに出る動画"))
        # 生存確認（20秒ごと）が届く間も「自動更新」に戻らない（読み直しも、止まっている間は打ち切られる）
        observe_until = time.monotonic() + 24
        while time.monotonic() < observe_until:
            assert browser.js(BADGE_OFF) is True, "画面の読み込みが失敗したままなのに「自動更新」に戻りました"
            time.sleep(0.5)
        assert server.slots_active == 1  # 知らせのつながりは閉じていない
        assert not browser.js(has_text("本文が止まったあとに出る動画")) and browser.js(TITLE_OK) is True
        server.faults.stall = False
        measured["止めるのをやめてから戻るまで"] = browser.wait_for(
            f'{BADGE_ON} && {has_text("本文が止まったあとに出る動画")}', 45, "次の読み直しで最新になり「自動更新」")
        assert browser.js("window.__e2eKeep") == 1

        # --- 読んでいる間の次の知らせ：読み込みは同時に1本だけ。終わった直後にもう一度読み、古い画面に戻らない ---
        time.sleep(3)
        server.faults.max_concurrent = 0
        server.faults.delay_next = 3.0
        page_before = server.faults.page_requests
        server.complete_new("遅れて届く1本目")
        _wait(lambda: server.faults.page_requests == page_before + 1, 5, "1回目の読み込みが始まる")
        server.complete_new("読んでいる間に完了した2本目")
        browser.wait_for(has_text("読んでいる間に完了した2本目"), 10, "2本目まで出る")
        assert server.faults.page_requests == page_before + 2, "読み込みの回数が違います"
        assert server.faults.max_concurrent == 1, "画面の読み込みが並んで走りました"
        for _ in range(8):  # 古い画面に戻らない
            text = browser.js(MAIN_TEXT)
            assert "読んでいる間に完了した2本目" in text and "遅れて届く1本目" in text
            time.sleep(0.5)
        assert server.faults.page_requests == page_before + 2
        browser.wait_for(BADGE_ON, 3, "自動更新")

    print("\n[E2E-03 実測]")
    for label, seconds in measured.items():
        print(f"  {label}: {seconds:.1f}秒")


def _start_worker(tmp_path, port: int, log_path):
    """本物の起動口を、一時 DB・偽の秘密で動かす。処理ループは長い間隔で待つだけ（外部は呼ばない）。"""
    secrets = tmp_path / "secrets"
    secrets.mkdir(exist_ok=True)
    for name in SECRET_NAMES:
        (secrets / name).write_text("7" * 40, encoding="utf-8")
    env = dict(os.environ, WORKER_SECRETS_PATH=str(secrets), WORKER_DB_PATH=str(tmp_path / "w.db"),
               WORKER_HOST="127.0.0.1", WORKER_PORT=str(port), STATUS_PAGE_ORIGIN=f"http://127.0.0.1:{port}",
               PACER_INTERVAL_SECONDS="3600")
    proc = subprocess.Popen([sys.executable, "-m", "docs_worker.main"], env=env, stdout=subprocess.DEVNULL,
                            stderr=open(log_path, "ab"), cwd=os.path.dirname(os.path.dirname(os.path.dirname(__file__))))
    for _ in range(100):
        try:
            urllib.request.urlopen(f"http://127.0.0.1:{port}/healthz", timeout=1)
            return proc
        except Exception:
            time.sleep(0.1)
    proc.kill()
    raise AssertionError("worker が起動しませんでした")


def test_e2e_03_sigterm_stops_the_worker_cleanly_while_a_stream_is_open(tmp_path):
    """止め方：知らせを開いたまま SIGTERM を送っても、止める処理を通り、10秒以内に、SIGKILL なしで終わる。"""
    port = free_port()
    origin = f"http://127.0.0.1:{port}"
    log_path = tmp_path / "worker.log"
    proc = _start_worker(tmp_path, port, log_path)
    killed = False
    try:
        with Browser() as browser:
            browser.open(f"{origin}/")
            browser.wait_for(BADGE_ON, 10, "題名の横が「自動更新」")
            extra = _open_streams(origin, 3)  # ブラウザのほかにも、知らせを開いたままにする

            started = time.monotonic()
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                killed = True
                proc.kill()
                proc.wait(5)
            stopped_in = time.monotonic() - started
            log = log_path.read_text(encoding="utf-8", errors="replace")
            assert not killed, f"10秒以内に終わらず、SIGKILL が要りました\n{log[-1500:]}"
            assert "処理ループを止めました" in log, log[-1500:]          # ① 止める処理を通った
            assert stopped_in < 10                                        # ② 10秒以内に終わった
            assert proc.returncode in (-signal.SIGTERM, 0), proc.returncode  # ③ SIGKILL（-9）ではない
            print(f"\n[E2E-03 実測] 知らせを4本開いたまま SIGTERM → {stopped_in:.2f}秒で終了（終了値 {proc.returncode}）")
            for stream in extra:
                stream.close()

            browser.wait_for(BADGE_OFF, 10, "止まったら「再接続中」")
            # 止まっている間に1本受け付けておく（動かし直したあと、画面が最新になることを見る）
            JobStore(tmp_path / "w.db").add_videos([("video000001", "https://youtu.be/video000001")],
                                                   datetime.now(timezone.utc))
            proc = _start_worker(tmp_path, port, log_path)
            back = browser.wait_for(f'{BADGE_ON} && document.querySelector(".strip .val").textContent === "1本"',
                                    60, "動かし直したあと「自動更新」に戻り、最新になる")
            print(f"[E2E-03 実測] 動かし直してから「自動更新」に戻るまで {back:.1f}秒")
    finally:
        if proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(10)
            except subprocess.TimeoutExpired:
                proc.kill()
