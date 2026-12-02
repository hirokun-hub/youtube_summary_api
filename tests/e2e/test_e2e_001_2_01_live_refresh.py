"""E2E-01（設計書001-2 変わること 1）：状態ページの1ページ目が、ひとりでに最新になる。

実行環境：ローカル。一時 DB の上で本物の create_app を 127.0.0.1 で動かし、共有ブラウザの自分のタブで開く。お金はかからない。
  .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_001_2_01_live_refresh.py -s
"""

import time
from datetime import datetime, timedelta, timezone

import pytest

from tests.e2e._browser import BADGE_ON, MAIN_TEXT, Browser, has_text
from tests.e2e._status_page_server import StatusPageServer

pytestmark = pytest.mark.e2e

JST = timezone(timedelta(hours=9))
CHANGE_WITHIN_SECONDS = 5
PICKED = 'document.querySelector(\'input[name="cost-day"]:checked\').dataset.date'
RADIO_COUNT = 'document.querySelectorAll(\'input[name="cost-day"]\').length'
SCROLL_Y = "Math.round(window.scrollY)"


def _pick_day(browser: Browser, date: str) -> None:
    """費用のグラフで、その日の棒を選ぶ（棒は label。押すと、その日の選択肢が選ばれる）。"""
    browser.js(f'document.querySelector(\'label[for="\' + document.querySelector(\'input[data-date="{date}"]\').id + \'"]\').click() || true')
    assert browser.js(PICKED) == date
    browser.js("window.scrollTo(0, 300) || true")  # 選ぶと、ブラウザが選択肢の見える位置へスクロールを動かすので、戻す
    assert browser.js(SCROLL_Y) == 300


def test_e2e_01_first_page_refreshes_by_itself():
    start = datetime(2026, 11, 28, 12, 0, 0, tzinfo=JST)
    measured = {}
    with StatusPageServer(start_at=start) as server, Browser() as browser:
        for i in range(8):
            server.complete_new(f"はじめからある完了 {i + 1}")
        browser.open(f"{server.origin}/")
        browser.wait_for(BADGE_ON, 10, "題名の横が「自動更新」")
        assert "変化があればすぐ画面が変わります。" in browser.js(MAIN_TEXT)

        # 日を一度も選んでいないときは、日付が変わったら新しい今日に従う
        assert browser.js(PICKED) == "2026-11-28" and browser.js(RADIO_COUNT) == 28
        server.set_time(datetime(2026, 11, 29, 0, 0, 3, tzinfo=JST))
        browser.wait_for(f"{RADIO_COUNT} === 29", CHANGE_WITHIN_SECONDS, "日付の変わり目（選んでいないとき）")
        assert browser.js(PICKED) == "2026-11-29"
        server.set_time(datetime(2026, 11, 29, 12, 0, 0, tzinfo=JST))

        # 下へスクロールし、今日以外の日を選び、ページに印を付ける（ページそのものが読み直されたら消える印）
        _pick_day(browser, "2026-11-27")
        browser.js("(window.__e2eKeep = 1)")
        # 変わっていない所は作り直さない：完了の一覧の画像と行・費用のグラフ・札は、画面が変わっても同じ要素のまま残る
        # はじめからある完了8件は、ジョブ ID（data-key）で行と画像を引いて、8行・8枚とも同じ要素のままかを見る
        browser.js("(window.__kept = [document.querySelector('.daily'), document.getElementById('live'), document.querySelector('main')]).length")
        rows = "Array.from(document.querySelectorAll('ul.list li[data-key]')).filter(li => !li.classList.contains('day'))"
        assert browser.js(f"(window.__rows = new Map({rows}.map(li => [li.dataset.key, [li, li.querySelector('img.thumb')]]))).size") == 8
        assert browser.js("Array.from(window.__rows.values()).every(([li, img]) => li && img && img.tagName === 'IMG')") is True
        kept = ("window.__kept.every(el => el && el.isConnected) && window.__kept[1] === document.getElementById('live')"
                " && window.__kept[2] === document.querySelector('main')"
                " && Array.from(window.__rows).every(([key, [li, img]]) => {"
                " const now = Array.from(document.querySelectorAll('ul.list li[data-key]')).find(el => el.dataset.key === key);"
                " return now === li && now.querySelector('img.thumb') === img; })")

        def changed(label: str, expression: str) -> None:
            """いまの書き込みで、5秒以内に画面が変わり、スクロール・選んだ日・印・「自動更新」が残る。"""
            measured[label] = browser.wait_for(expression, CHANGE_WITHIN_SECONDS, label)
            assert browser.js(SCROLL_Y) == 300, label
            assert browser.js(PICKED) == "2026-11-27", label
            assert browser.js("window.__e2eKeep") == 1, f"{label}：ページそのものが読み直されました"
            assert browser.js(kept) is True, f"{label}：変わっていない所まで作り直されました"
            browser.wait_for(BADGE_ON, 3, f"{label}のあとも「自動更新」")

        waiting = 'document.querySelector(".strip .val").textContent'
        processing = 'document.querySelector("h2 + .card, h2 + .empty").innerText'

        # 待ちがあって処理中が無い間は、「次の1本まで あと◯秒」が出て、秒が減り、棒が伸びる（止まって見えない）
        server.store.set_caption_next_allowed_at(server.now() + timedelta(seconds=14))
        server.accept()
        changed("受付", f'{waiting} === "1本" && ({processing}).includes("次の1本まで あと")')
        left = 'parseInt(document.querySelector(".next .elapsed[data-until]").textContent)'
        bar = 'parseFloat(document.querySelector(".next .bar").style.width)'
        left_before, bar_before = browser.js(left), browser.js(bar)
        assert 5 <= left_before <= 14 and 76 <= bar_before <= 92, (left_before, bar_before)
        time.sleep(3)
        assert browser.js(left) < left_before and browser.js(bar) > bar_before
        # 予約はそのまま（何も書き込まない）で期限を待つ：同じカードのまま、script が「まもなく始まります」に替える。
        # その間、画面は1回も読み直さない（サーバーが描いた「まもなく」を受け取ったのではない）
        browser.js("(window.__nextCard = document.querySelector('.card.next')).className")
        page_requests = server.faults.page_requests
        browser.wait_for('document.querySelector(".next.soon") !== null', 20, "まもなく始まります")
        assert browser.js("window.__nextCard === document.querySelector('.card.next.soon')") is True
        assert server.faults.page_requests == page_requests, "「まもなく」に替わる間に、画面を読み直しました"
        assert "まもなく始まります" in browser.js(f"({processing})") and "あと" not in browser.js(f"({processing})")
        job_id = server.claim()
        changed("処理中にした（字幕の段階）", f'{waiting} === "0本" && ({processing}).includes("字幕中")')
        # 処理中のカードの画像も、段階が変わるあいだ同じ要素のまま残る
        browser.js("(window.__procImg = document.querySelector('h2 + .card img.thumb')).tagName")
        server.save_caption(job_id, "進んでいく動画")
        changed("段階の切り替わり（要約）", f'({processing}).includes("要約中") && ({processing}).includes("進んでいく動画")')
        server.save_summary(job_id)
        changed("段階の切り替わり（文書）", f'({processing}).includes("文書中")')
        assert browser.js("window.__procImg.isConnected") is True, "処理中のカードの画像が作り直されました"
        server.finish(job_id)
        changed("完了", 'document.querySelector("ul.list").innerText.includes("進んでいく動画")'
                        f' && ({processing}).trim() === "なし"')

        server.accept()
        failed_id = server.claim()
        server.fail_caption_twice(failed_id, "失敗で確定する動画")
        server.fail_for_good(failed_id)
        changed("失敗", 'document.querySelectorAll("ul.list")[1].innerText.includes("失敗で確定する動画")')

        server.pause()
        changed("一時停止", 'document.querySelector(".pill").textContent.includes("一時停止中")'
                            f' && {has_text("OpenAI の残高・利用上限切れ")}')
        server.resume()
        changed("再開", 'document.querySelector(".pill").textContent.includes("動作中")')

        # 日付の変わり目（同じ月の中）：時計を日本時間の0時の後へ進めると、画面が変わる。選んだ日は残る
        assert browser.js(RADIO_COUNT) == 29
        server.set_time(datetime(2026, 11, 30, 0, 0, 3, tzinfo=JST))
        changed("日付の変わり目", f"{RADIO_COUNT} === 30")
        assert browser.js('document.querySelector(\'input[name="cost-day"][checked]\').dataset.date') == "2026-11-30"

        # 月の変わり目：11月30日を選んだまま、時計を12月1日へ進める。11月30日の選択肢は無いので、今日（12/1）が選ばれる
        _pick_day(browser, "2026-11-30")
        server.set_time(datetime(2026, 12, 1, 0, 0, 3, tzinfo=JST))
        measured["月の変わり目"] = browser.wait_for(f"{RADIO_COUNT} === 1", CHANGE_WITHIN_SECONDS, "月の変わり目")
        assert browser.js(PICKED) == "2026-12-01"  # 前の月の cd30 や、番号が同じ別の日を選ばない
        assert browser.js('document.querySelector(\'input[name="cost-day"]:checked\').id') == "cd1"
        assert "12/1" in browser.js('document.querySelector(".readout").innerText')
        assert browser.js("window.__e2eKeep") == 1 and browser.js(SCROLL_Y) == 300
        # 今日以外の日（もう無い 11/27）を選んでいた場合も、同じく今日になる（前の月の日を選び直さない）
        server.set_time(datetime(2026, 12, 3, 12, 0, 0, tzinfo=JST))
        browser.wait_for(f"{RADIO_COUNT} === 3", CHANGE_WITHIN_SECONDS, "12/3 の画面")
        _pick_day(browser, "2026-12-02")
        server.accept()
        browser.wait_for(f'{waiting} === "1本"', CHANGE_WITHIN_SECONDS, "受付（12月）")
        assert browser.js(PICKED) == "2026-12-02"  # 同じ月の中で選んだ日は、入れ替えのあとも選ばれたまま
        # ほかの日を選んでから今日（12/3）を選び直したときも、自分で選んだ日として扱う。日付が変わっても 12/3 のまま
        _pick_day(browser, "2026-12-03")
        server.set_time(datetime(2026, 12, 4, 0, 0, 3, tzinfo=JST))
        browser.wait_for(f"{RADIO_COUNT} === 4", CHANGE_WITHIN_SECONDS, "日付の変わり目（今日を選び直したあと）")
        assert browser.js(PICKED) == "2026-12-03"
        assert browser.js('document.querySelector(\'input[name="cost-day"][checked]\').dataset.date') == "2026-12-04"
        assert browser.js("window.__e2eKeep") == 1 and browser.js(SCROLL_Y) == 300

        # 2ページ目より後は、自動では読み直されない（完了を21件にして /?page=2 を開く）
        server.claim()
        for i in range(12):
            if i:
                server.accept()
                server.claim()
            job = server.store.status_snapshot(server.now()).processing
            server.save_caption(job.job_id, f"ページ分け用の完了 {i + 1}")
            server.save_summary(job.job_id)
            server.finish(job.job_id)
        assert server.store.status_snapshot(server.now()).completed_total == 21
        browser.goto(f"{server.origin}/?page=2")
        assert "2 / 2 ページ" in browser.js(MAIN_TEXT)
        assert browser.js('document.querySelector("main").dataset.mark === undefined') is True
        assert browser.js('document.getElementById("live") === null') is True
        browser.js("(window.__e2eKeep = 2)")
        before_text = browser.js(waiting)
        time.sleep(3)  # 1ページ目のときの知らせの接続が閉じるのを待つ
        assert server.slots_active == 0, "2ページ目が知らせにつないでいます"
        root_requests = server.faults.requests_by_path.get("/", 0)
        server.accept()
        time.sleep(10)
        assert browser.js(waiting) == before_text and browser.js("window.__e2eKeep") == 2
        assert server.faults.requests_by_path.get("/", 0) == root_requests and server.slots_active == 0

        # JavaScript を切ると、60秒で / を読み直す（noscript の読み直し）。確かめはサーバーが受けた数で行う
        root_requests = server.faults.requests_by_path.get("/", 0)
        page_requests = server.faults.page_requests
        browser.disable_javascript_and_go(f"{server.origin}/")
        deadline = time.monotonic() + 15
        while server.faults.requests_by_path.get("/", 0) < root_requests + 1 and time.monotonic() < deadline:
            time.sleep(0.2)
        assert server.faults.requests_by_path.get("/", 0) == root_requests + 1, "JavaScript を切ったページが開けていません"
        opened = time.monotonic()
        time.sleep(5)
        assert server.slots_active == 0, "JavaScript を切ったのに、知らせにつないでいます"
        deadline = opened + 70
        while server.faults.requests_by_path.get("/", 0) < root_requests + 2 and time.monotonic() < deadline:
            time.sleep(0.5)
        measured["JavaScript なしの読み直しまで"] = time.monotonic() - opened
        assert server.faults.requests_by_path.get("/", 0) == root_requests + 2, "60秒たっても / を読み直しませんでした"
        assert 55 <= measured["JavaScript なしの読み直しまで"] <= 66, measured
        assert server.faults.page_requests == page_requests  # script は動いていない（画面の入れ替え用の入口を読んでいない）
        browser.close_tab()

    print("\n[E2E-01 実測] 書き込みから画面が変わるまでの秒数:")
    for label, seconds in measured.items():
        print(f"  {label}: {seconds:.1f}秒")
