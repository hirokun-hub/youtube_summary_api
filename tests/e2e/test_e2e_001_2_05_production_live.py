"""E2E-05（設計書001-2 step 5）：本番でも動く（Mac から確かめられる部分）。

実行環境：デプロイ後の本番。Tailscale の中の Mac から、本番の状態ページ（Tailscale serve の中継ごし）を読むだけ。書き込まない。お金はかからない。
  .venv/bin/python -m pytest -m e2e tests/e2e/test_e2e_001_2_05_production_live.py -s
iPhone のホーム画面からの確かめ・動画を1本送る確かめ・Tailscale を切る確かめは、ユーザーの協力で行う（このファイルには無い）。
"""

import base64
import hashlib
import re
import time
import urllib.request

import pytest

pytestmark = pytest.mark.e2e

ORIGIN = "https://endoke-pc.tailee48cd.ts.net:8445"
EVENTS = "/api/v1/status/events"
PAGE = "/api/v1/status/page"


def test_e2e_05_production_page_csp_and_events_through_the_relay():
    with urllib.request.urlopen(f"{ORIGIN}/", timeout=15) as res:
        assert res.status == 200
        csp = res.headers["Content-Security-Policy"]
        html = res.read().decode("utf-8")

    # CSP の connect-src は、本番の住所の2つの道ちょうどだけ。script-src は、ページの script のハッシュと一致する
    assert f"connect-src {ORIGIN}{EVENTS} {ORIGIN}{PAGE}" in csp, csp
    scripts = re.findall(r"<script>(.*?)</script>", html, flags=re.S)
    assert len(scripts) == 1
    digest = base64.b64encode(hashlib.sha256(scripts[0].encode("utf-8")).digest()).decode("ascii")
    assert f"script-src 'sha256-{digest}'" in csp, csp
    mark = re.search(r'<main[^>]* data-mark="([0-9a-f]{16})"', html)
    assert mark, "1ページ目の <main> に目印がありません"
    assert '<button type="button" id="live"' in html and "「自動更新」を押すと、今すぐ読み直します。" in html

    # 画面の入れ替え用の入口も、同じ形の画面を返す
    with urllib.request.urlopen(f"{ORIGIN}{PAGE}", timeout=15) as res:
        assert res.status == 200 and res.headers["Content-Type"].startswith("text/html")
        assert re.search(r'<main[^>]* data-mark="[0-9a-f]{16}"', res.read().decode("utf-8"))

    # 知らせ：最初の目印が5秒以内に届き、次の生存確認が20秒後（±5秒）に届く（中継でためこまれていない）
    started = time.monotonic()
    with urllib.request.urlopen(f"{ORIGIN}{EVENTS}", timeout=40) as stream:
        assert stream.headers["Content-Type"].startswith("text/event-stream")
        first_at = next_at = None
        first_lines = []
        while next_at is None:
            line = stream.readline()
            assert line, "知らせが途中で閉じました"
            line = line.decode("utf-8").rstrip("\n")
            now = time.monotonic() - started
            if first_at is None:
                first_lines.append(line)
                if line.startswith("data: "):
                    assert re.fullmatch(r"data: [0-9a-f]{16}", line), "目印の形が違います"
                    first_at = now
            elif line:  # 最初の目印のあとに届いた、次の1行（20秒ごとの生存確認。その前に変化があれば、その目印）
                next_at = now
    assert "event: mark" in first_lines
    assert first_at <= 5, f"最初の目印が {first_at:.1f}秒かかりました"
    # 変化が無ければ、次に届くのは20秒後（±5秒）の生存確認。25秒を超えたら、中継がためこんでいる
    assert next_at - first_at <= 25, f"次の知らせが {next_at - first_at:.1f}秒後でした"
    print(f"\n[E2E-05 実測] 最初の目印まで {first_at:.2f}秒・次の知らせまで {next_at - first_at:.1f}秒後")
