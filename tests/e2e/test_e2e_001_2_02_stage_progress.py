"""E2E-02（設計書001-2 変わること 2）：処理中の1本の進み具合（3本のバー・段階の名前・秒）が動く。

実行環境：ローカル。一時 DB の上で本物の create_app を 127.0.0.1 で動かし、共有ブラウザの自分のタブで開く。お金はかからない。
  .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_001_2_02_stage_progress.py -s
画面の画像（iPhone の幅・明るい画面と暗い画面）を docs/e2e-records/001-2_images/ に置く（見た目の合否は step 4 でユーザーが決める）。
"""

import re
import time
from pathlib import Path

import pytest

from tests.e2e._browser import BADGE_ON, SEGMENTS, Browser
from tests.e2e._status_page_server import StatusPageServer, video_id

pytestmark = pytest.mark.e2e

IMAGES = Path(__file__).resolve().parents[2] / "docs" / "e2e-records" / "001-2_images"
CARD = 'document.querySelector("h2 + .card").innerText'
NOW_SECONDS = 'document.querySelector(".seg.now .elapsed").textContent'
TOTAL_SECONDS = 'document.querySelector(".progress .total .elapsed").textContent'


def _seconds(text: str) -> int:
    match = re.fullmatch(r"(?:(\d+)分)?(\d+)秒", text)
    assert match, text
    return int(match.group(1) or 0) * 60 + int(match.group(2))


def _style(browser: Browser, selector: str, prop: str, pseudo: str = "") -> str:
    pseudo_arg = f', "{pseudo}"' if pseudo else ""
    return browser.js(f'getComputedStyle(document.querySelector("{selector}"){pseudo_arg}).{prop}')


def _segments_are(browser: Browser, expected: list, timeout: float = 5) -> None:
    states = [state for state, _ in expected]
    browser.wait_for(f'JSON.stringify(({SEGMENTS}).map(s => s[0])) === {repr(str(states).replace(chr(39), chr(34)).replace(", ", ","))}',
                     timeout, f"バーの状態が {states}")
    segments = browser.js(SEGMENTS)
    for (state, label), (got_state, got_label) in zip(expected, segments):
        assert got_state == state
        assert re.fullmatch(label, got_label), (label, got_label)


def _shots(browser: Browser, name: str) -> None:
    """iPhone の幅で、明るい画面と暗い画面の画像を撮る（画面の上の端から）。"""
    browser.js("window.scrollTo(0, 0) || true")
    for scheme in ("light", "dark"):
        browser.color_scheme(scheme)
        time.sleep(0.4)
        browser.screenshot(str(IMAGES / f"E2E-02_{name}_{scheme}.png"))
    browser.color_scheme(None)


def test_e2e_02_stage_progress_moves():
    IMAGES.mkdir(parents=True, exist_ok=True)
    with StatusPageServer() as server, Browser() as browser:
        server.complete_new("前に完了した動画")
        server.accept()
        job_id = server.claim()
        browser.open(f"{server.origin}/")
        browser.wait_for(BADGE_ON, 10, "題名の横が「自動更新」")

        # 字幕の段階：題名が分かるまでは「題名を取得中…」と動画 ID
        _segments_are(browser, [("now", r"字幕中 \d+秒"), ("todo", "要約"), ("todo", "文書")])
        card = browser.js(CARD)
        assert "題名を取得中…" in card and video_id(2) in card
        assert browser.js('document.querySelector(".progress .total").textContent').startswith("始めてから ")

        # いまの段階の秒と「始めてから」の秒が、3秒待つと3秒（±1秒）進む
        before = (_seconds(browser.js(NOW_SECONDS)), _seconds(browser.js(TOTAL_SECONDS)))
        started = time.monotonic()
        time.sleep(3)
        after = (_seconds(browser.js(NOW_SECONDS)), _seconds(browser.js(TOTAL_SECONDS)))
        waited = time.monotonic() - started
        for b, a in zip(before, after):
            assert abs((a - b) - waited) <= 1, (before, after, waited)
        print(f"\n[E2E-02 実測] {waited:.1f}秒待つと、いまの段階は {after[0] - before[0]}秒、「始めてから」は {after[1] - before[1]}秒進んだ")

        # 見た目（§5-4）：いまの段階は青い光が流れ続け、まだの段階は灰色
        assert _style(browser, ".seg.now .track", "animationName", "::after") == "slide"
        assert _style(browser, ".seg.now .track", "animationDuration", "::after") == "1.6s"
        assert _style(browser, ".seg.now .name", "fontWeight") == "700"
        assert _style(browser, "#live i", "animationName") == "beat" and _style(browser, "#live i", "animationDuration") == "2s"
        todo_bar = _style(browser, ".seg.todo .track", "backgroundColor")
        # 3本のバーは、カードの横幅いっぱいに等分で並ぶ
        widths = browser.js('[...document.querySelectorAll(".seg")].map(e => Math.round(e.getBoundingClientRect().width))')
        card_width = browser.js('Math.round(document.querySelector(".progress").getBoundingClientRect().width)')
        assert max(widths) - min(widths) <= 1 and sum(widths) + 16 == pytest.approx(card_width, abs=2), (widths, card_width)

        # 字幕の保存のあと：題名とチャンネル名、字幕は済み（緑）
        time.sleep(2)
        server.save_caption(job_id, "進み具合を見る動画", "見本のチャンネル")
        _segments_are(browser, [("done", "✓字幕"), ("now", r"要約中 \d+秒"), ("todo", "文書")])
        card = browser.js(CARD)
        assert "進み具合を見る動画" in card and "見本のチャンネル" in card and "題名を取得中" not in card
        assert _seconds(browser.js(NOW_SECONDS)) < _seconds(browser.js(TOTAL_SECONDS))  # 段階の秒は、段階が変わると数え直す
        done_bar = _style(browser, ".seg.done .track", "backgroundColor")
        assert done_bar != todo_bar and _style(browser, ".seg.done .name", "color") == done_bar
        _shots(browser, "summary")

        server.save_summary(job_id)
        _segments_are(browser, [("done", "✓字幕"), ("done", "✓要約"), ("now", r"文書中 \d+秒")])
        server.finish(job_id)
        browser.wait_for('document.querySelector("h2 + .empty") !== null', 5, "処理中が「なし」")

        # 字幕が2回失敗して失敗文書を作っている1本：段階は「文書」。字幕は失敗（赤）、要約は省略（点線）。題名は出る
        server.accept()
        failed_id = server.claim()
        server.fail_caption_twice(failed_id, "字幕が取れなかった動画")
        _segments_are(browser, [("failed", "✕字幕（失敗）"), ("skipped", "－要約（省略）"), ("now", r"文書中 \d+秒")])
        assert "字幕が取れなかった動画" in browser.js(CARD)
        failed_bar = _style(browser, ".seg.failed .track", "backgroundColor")
        assert failed_bar not in (done_bar, todo_bar)  # 済みと見分けがつく
        assert _style(browser, ".seg.failed .name", "color") == failed_bar and _style(browser, ".seg.failed .name", "fontWeight") == "700"
        assert "repeating-linear-gradient" in _style(browser, ".seg.skipped .track", "backgroundImage")
        # 「（失敗）」「（省略）」は読み上げ用で、目には見えない
        assert browser.js('[...document.querySelectorAll(".seg .sr")].map(e => e.getBoundingClientRect().width)') == [1, 1]
        _shots(browser, "caption_failed")
        server.fail_for_good(failed_id)

        # 要約が2回失敗して失敗文書を作っている1本：字幕は済み、要約は失敗
        server.accept()
        summary_failed_id = server.claim()
        server.save_caption(summary_failed_id, "要約が作れなかった動画")
        server.fail_summary_twice(summary_failed_id)
        _segments_are(browser, [("done", "✓字幕"), ("failed", "✕要約（失敗）"), ("now", r"文書中 \d+秒")])
        assert "要約が作れなかった動画" in browser.js(CARD)
        _shots(browser, "summary_failed")

        # 動きを減らす設定のときは、点の脈と光の流れを止める
        browser.cli("set-reduced-motion", "reduce")
        assert _style(browser, ".seg.now .track", "animationName", "::after") == "none"
        assert _style(browser, "#live i", "animationName") == "none"
        browser.cli("clear-reduced-motion")
