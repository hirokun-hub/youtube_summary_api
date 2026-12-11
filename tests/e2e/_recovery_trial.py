"""E2E-002-02・03 で使う、試し用の入れ物とバッチの実行（設計書002 §7）。

決まり：
- 入れ物の名前は `e2e-002-<その回だけの文字>-` で始める
- バッチには、その回に作った入れ物の ID だけを調べさせる（本番の入れ物に触らない）
- 終わりに消すのは、その回に作った ID だけ

「直せる失敗」は、別の入れ物にポートをふさがせて起動を失敗させ、あとでふさぐ側を消して作る。
（つないだファイルを消して作り直す方法は、Docker Desktop が古いファイルを指し続けて直らなかった。実測記録）
"""

import base64
import json
import random
import secrets
import shlex
import subprocess
from pathlib import Path
from typing import NamedTuple

from tests.e2e._windows_host import REMOTE, powershell, run_powershell

REPO = Path(__file__).resolve().parents[2]
BATCH = REPO / "scripts" / "windows" / "Start-FailedContainers.ps1"
IMAGE = "alpine"  # この PC にすでにある小さなイメージ
_READ_LOG = (
    r"$p = Join-Path $env:LOCALAPPDATA 'ContainerRecovery\recovery.log'" "\n"
    "if (Test-Path -LiteralPath $p) { [Convert]::ToBase64String([IO.File]::ReadAllBytes($p)) }"
)


def wsl(command: str, input_bytes: bytes | None = None, check: bool = True, timeout: int = 300) -> str:
    done = subprocess.run(["ssh", REMOTE, command], input=input_bytes, capture_output=True, timeout=timeout)
    if check:
        assert done.returncode == 0, f"WSL2 のコマンドが失敗しました: {command}\n{done.stderr.decode()[-2000:]}"
    return done.stdout.decode("utf-8", "replace")


def docker(*args: str, check: bool = True) -> str:
    return wsl("docker " + shlex.join(args), check=check).strip()


class BatchRun(NamedTuple):
    code: int
    lines: list[str]  # この実行でログに増えた行
    text: str

    def assert_last_line_has_exit_code(self) -> None:
        assert self.lines, "ログに何も増えていません"
        assert self.lines[-1].endswith(f"終わり: 番号 {self.code}"), self.lines[-1]


def _read_log() -> bytes:
    return base64.b64decode(powershell(_READ_LOG).strip())


class Trial:
    def __init__(self) -> None:
        self.prefix = f"e2e-002-{secrets.token_hex(4)}"
        self.ids: dict[str, str] = {}
        self.directory = f"/tmp/{self.prefix}"
        self._batch_path: str | None = None
        self._next_port = random.randint(41000, 48000)

    def name(self, key: str) -> str:
        return f"{self.prefix}-{key}"

    def port(self) -> int:
        self._next_port += 1
        return self._next_port

    def create(self, key: str, *options: str, command: tuple[str, ...] = ("sleep", "600")) -> str:
        container_id = docker("create", "--name", self.name(key), *options, IMAGE, *command)
        self.ids[key] = container_id
        return container_id

    def start(self, key: str, expect_failure: bool = False) -> None:
        done = subprocess.run(["ssh", REMOTE, f"docker start {self.ids[key]}"], capture_output=True, timeout=120)
        assert (done.returncode != 0) is expect_failure, f"{key} の起動の結果が想定と違います: {done.stderr.decode()}"

    def remove(self, key: str) -> None:
        # 消せたと分かってから控えを外す（消せなかった ID を、最後の片付けで見失わないように）
        docker("rm", "-f", self.ids[key])
        del self.ids[key]

    def state(self, key: str) -> dict[str, str]:
        fields = "{{.State.Status}}|{{.State.Restarting}}|{{.State.StartedAt}}|{{.State.Error}}"
        status, restarting, started_at, error = docker("inspect", "--format", fields, self.ids[key]).split("|", 3)
        return {"status": status, "restarting": restarting, "started_at": started_at, "error": error}

    def make_one_fixable(self) -> str:
        """起こせば直る失敗（unless-stopped）を1つ用意して、ID を返す。名前の末尾は fix。"""
        port = self.port()
        self.create("blocker", "-p", f"127.0.0.1:{port}:81")
        self.start("blocker")
        self.create("fix", "--restart", "unless-stopped", "-p", f"127.0.0.1:{port}:80")
        self.start("fix", expect_failure=True)
        self.remove("blocker")
        return self.ids["fix"]

    def make_six(self) -> list[str]:
        """設計書の E2E-02 の6つを用意して、ID を 1〜6 の順に返す。"""
        ports = {key: self.port() for key in ("1", "2", "5", "6")}
        publish = [arg for p in ports.values() for arg in ("-p", f"127.0.0.1:{p}:{p}")]
        self.create("blocker", *publish)
        self.start("blocker")

        def fixable(key: str, restart: str, **kwargs) -> None:
            self.create(key, "--restart", restart, "-p", f"127.0.0.1:{ports[key]}:80", **kwargs)
            self.start(key, expect_failure=True)

        fixable("1", "unless-stopped")
        fixable("2", "no")
        self.create("3", "--restart", "unless-stopped")
        self.start("3")
        docker("stop", "-t", "1", self.ids["3"])
        self.create("4", "--restart", "unless-stopped", command=("/no/such/command",))
        self.start("4", expect_failure=True)
        fixable("5", "unless-stopped", command=("sh", "-c", "sleep 2; exit 1"))
        fixable("6", "unless-stopped")
        self.remove("blocker")  # これで 1・2・5・6 は、起こせば動くようになる

        for key in ("1", "2", "4", "5", "6"):
            state = self.state(key)
            assert state["status"] == "created" and state["error"], f"{key} が起動の失敗になっていません: {state}"
        assert self.state("3")["status"] == "exited" and not self.state("3")["error"]
        return [self.ids[key] for key in "123456"]

    def others_snapshot(self) -> dict[str, str]:
        """この回に作ったもの以外の、すべての入れ物の ID・状態・始まった時刻。"""
        out = wsl("docker inspect --format '{{.Id}} {{.State.Status}} {{.State.StartedAt}}' $(docker ps -aq --no-trunc)")
        mine = set(self.ids.values())
        rows = (line.split(" ", 1) for line in out.splitlines() if line)
        return {container_id: rest for container_id, rest in rows if container_id not in mine}

    def leftovers(self) -> list[str]:
        """前の実行の残り。消さずに知らせる。"""
        names = docker("ps", "-a", "--format", "{{.Names}}").splitlines()
        return [n for n in names if n.startswith("e2e-002-") and not n.startswith(self.prefix)]

    def batch_path(self) -> str:
        """手元のバッチを WSL2 の一時フォルダに写し、Windows から見たパスを返す（バイト列をそのまま写す）。"""
        if self._batch_path is None:
            target = f"{self.directory}/{BATCH.name}"
            wsl(f"mkdir -p {self.directory} && cat > {target}", input_bytes=BATCH.read_bytes())
            self._batch_path = wsl(f"wslpath -w {target}").strip()
        return self._batch_path

    def run_batch(self, ids: list[str], ignore_names: tuple[str, ...] = (), setup: str = "") -> BatchRun:
        assert ids and all(ids), "ID を渡さずに動かすと、本番の入れ物も調べてしまいます"
        arguments = f"-OnlyIds '{','.join(ids)}' -SettleSeconds 3 -DockerWaitSeconds 60"
        if ignore_names:
            arguments += f" -AlsoIgnoreNames '{','.join(ignore_names)}'"
        path = self.batch_path()
        before = _read_log()
        result = run_powershell(
            f"{setup}\n"
            r'& "$env:SystemRoot\System32\WindowsPowerShell\v1.0\powershell.exe" -NoProfile -ExecutionPolicy Bypass '
            f"-File '{path}' {arguments}\n"
            "exit $LASTEXITCODE",
            timeout=600,
        )
        after = _read_log()
        added = after[len(before):] if after.startswith(before) else after  # 途中で .1 へ移ったら、全部が今回の分
        text = added.decode("utf-8-sig")
        print(f"\n[バッチの終わりの番号 {result.code}]\n{text}{result.err}")
        return BatchRun(result.code, text.splitlines(), text)

    def cleanup(self) -> None:
        """この回に作った ID だけを消す。消しきれなかったら、テストの失敗として知らせる。"""
        try:
            if self.ids:
                docker("rm", "-f", *self.ids.values(), check=False)
                remaining = set(self.ids.values()) & set(docker("ps", "-aq", "--no-trunc").split())
                assert not remaining, f"試し用の入れ物を消せませんでした（手で消してください）: {sorted(remaining)}"
                self.ids.clear()
        finally:
            wsl(f"rm -rf {self.directory}", check=False)

    def run_loaded(self, ids: list[str], prepare: str, docker_wait_seconds: int = 60) -> dict[str, str]:
        """バッチを「. ファイル名」で読み込み、$prepare で中の値を差し替えてから動かす（同じ PowerShell の中で）。

        ログは一時ファイルに書かせて、その中身と、終わりの番号・かかった秒数を返す。
        """
        assert ids and all(ids), "ID を渡さずに動かすと、本番の入れ物も調べてしまいます"
        log = f"$env:TEMP\\{self.prefix}-loaded.log"
        script = (
            f". '{self.batch_path()}' -OnlyIds '{','.join(ids)}' -SettleSeconds 0 -DockerWaitSeconds {docker_wait_seconds}\n"
            "if (-not $RestrictToIds) { throw '調べる入れ物が絞られていません' }\n"
            f"$LogPath = \"{log}\"\n"
            f"{prepare}\n"
            "$watch = [Diagnostics.Stopwatch]::StartNew()\n"
            "$code = Invoke-Main\n"
            "$seconds = $watch.Elapsed.TotalSeconds\n"
            "Get-Variable -Name lock -ValueOnly -ErrorAction SilentlyContinue | ForEach-Object { $_.Dispose() }\n"
            f"$text = if (Test-Path -LiteralPath \"{log}\") {{ [IO.File]::ReadAllText(\"{log}\") }} else {{ '' }}\n"
            f"Remove-Item -LiteralPath \"{log}\" -Force -ErrorAction SilentlyContinue\n"
            "ConvertTo-Json -Compress @{ code = \"$code\"; seconds = \"$seconds\"; log = $text }"
        )
        result = json.loads(powershell(script, timeout=600).strip().splitlines()[-1])
        print(f"\n[読み込んで動かした結果 番号 {result['code']}・{float(result['seconds']):.1f}秒]\n{result['log']}")
        return result
