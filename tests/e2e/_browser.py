"""e2e からブラウザを動かす道具（設計書001-2 §0-1）。

ブラウザは `playwright-cli` で動かし、開く・つなぐ・抜けるは `shared-browser` スキルの手順に従う
（点検 → connect → 自分のタブを tab-new → … → tab-close → leave）。リポジトリの Chrome は1つで、ほかの AI と共有する。
コマンドは、connect が示す元のリポジトリの一番上で打つ（worktree の中で打つと、別の Chrome が開く）。
"""

import json
import re
import subprocess
import time

SHARED_BROWSER = "/Users/hironomac2025/.agents/skills/shared-browser/scripts/shared_browser.py"
CLI_TIMEOUT_SECONDS = 30


class Browser:
    """自分の接続口と自分のタブ。with で使う（終わりに自分のタブを閉じて抜ける）。"""

    def __init__(self):
        self.me = None
        self.cwd = None
        self._tab_open = False

    def __enter__(self) -> "Browser":
        subprocess.run(["python3", SHARED_BROWSER, "check-config", "--fix"], check=True, capture_output=True, text=True)
        out = subprocess.run(["python3", SHARED_BROWSER, "connect"], check=True, capture_output=True, text=True).stdout
        me = re.search(r"^つないだ: (sb-[A-Za-z0-9-]+)", out, flags=re.M)
        cwd = re.search(r"^コマンドを打つフォルダ: (.+)$", out, flags=re.M)
        assert me and cwd, "接続口の名前か、コマンドを打つフォルダが読めませんでした"
        self.me, self.cwd = me.group(1), cwd.group(1).strip()
        return self

    def __exit__(self, *exc) -> None:
        try:
            if self._tab_open:
                self.cli("tab-close", check=False)
        finally:
            subprocess.run(["python3", SHARED_BROWSER, "leave", "--me", self.me], capture_output=True, text=True)

    def cli(self, *args: str, check: bool = True, timeout: float = CLI_TIMEOUT_SECONDS) -> str:
        result = subprocess.run(["playwright-cli", f"-s={self.me}", *args], cwd=self.cwd, capture_output=True,
                                text=True, timeout=timeout)
        if check and result.returncode != 0:
            raise AssertionError(f"playwright-cli {args[0]} が失敗しました: {result.stdout[-500:]}{result.stderr[-500:]}")
        return result.stdout

    def open(self, url: str, width: int = 390, height: int = 844) -> None:
        """自分のタブを開く（最初の操作）。iPhone の幅にする。"""
        assert not self._tab_open, "自分のタブはもう開いています（同じタブでの移動は goto）"
        self.cli("tab-new", url)
        self._tab_open = True
        self.cli("resize", str(width), str(height))

    def goto(self, url: str) -> None:
        self.cli("goto", url)

    def js(self, expression: str):
        """ページの中で式を評価して、値を返す。"""
        out = self.cli("--raw", "eval", f"() => JSON.stringify({expression})").strip()
        if not out or out == "undefined":
            return None
        return json.loads(json.loads(out))

    def wait_for(self, expression: str, timeout: float, what: str, interval: float = 0.2):
        """式が真になるまで待ち、かかった秒数を返す。期限までにならなければ失敗。"""
        started = time.monotonic()
        last = None
        while time.monotonic() - started < timeout:
            last = self.js(expression)
            if last:
                return time.monotonic() - started
            time.sleep(interval)
        raise AssertionError(f"{timeout:.0f}秒待っても「{what}」になりませんでした（最後の値: {last!r}）")

    def screenshot(self, path: str) -> None:
        self.cli("screenshot", "--filename", path)

    def color_scheme(self, scheme: str | None) -> None:
        if scheme:
            self.cli("set-color-scheme", scheme)
        else:
            self.cli("clear-color-scheme")

    def console(self) -> str:
        return self.cli("console")

    def disable_javascript_and_go(self, url: str) -> None:
        """このタブの JavaScript を切ってから url を開く。切ったあとはページの中の評価が返らなくなるので、
        コマンドの返事を待たない（確かめはサーバーの側で行う）。このあと使えるのは close_tab だけ。"""
        code = ("async page => { const s = await page.context().newCDPSession(page);"
                " await s.send('Emulation.setScriptExecutionDisabled', {value: true});"
                f" page.goto({json.dumps(url)}).catch(() => {{}}); return 'ok'; }}")
        try:
            self.cli("--raw", "run-code", code, check=False, timeout=8)
        except subprocess.TimeoutExpired:
            pass

    def close_tab(self) -> None:
        if self._tab_open:
            self.cli("tab-close", check=False)
            self._tab_open = False


# --- ページの中を読む式（状態ページ用） ---

BADGE = 'document.getElementById("live-text") && document.getElementById("live-text").textContent'
BADGE_ON = f'({BADGE}) === "自動更新" && document.getElementById("live").className === "live on"'
BADGE_OFF = f'({BADGE}) === "再接続中" && document.getElementById("live").className === "live off"'
MAIN_TEXT = 'document.querySelector("main").innerText'
SEGMENTS = ('[...document.querySelectorAll(".seg")].map(e => [e.className.replace("seg ", ""),'
            ' e.querySelector(".name").textContent])')


def has_text(text: str) -> str:
    return f"({MAIN_TEXT}).includes({json.dumps(text)})"
