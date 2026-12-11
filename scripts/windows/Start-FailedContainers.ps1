# 起動に失敗して止まった入れ物を起こすバッチ（設計書 002）
#
# ログオンのたびに、タスク スケジューラが「ふつうの権限」（管理者ではない）で動かす。
# することは「起こす」だけ。入れ物を止める・消す・作り直す・設定を変える命令は書かない。
# 外とは通信しない。話す相手は、この PC の Docker Desktop と WSL2 だけ。
# このファイルは「UTF-8・BOM つき」で保存する（BOM が無いと Windows PowerShell 5.1 が日本語を化けさせる）。
#
# 終わりの番号：0=すべて起こせた・対象なし / 1=起こせなかった入れ物がある /
#               2=Docker か Ubuntu を待ちきれなかった / 3=入れ物を調べられなかった
#               ログを1行でも書けなかったときは、これに 10 を足す（10〜13）
param(
    # ↓ここの引数は試し（e2e）のためだけのもの。タスクの登録には書かない
    [string]$OnlyIds,              # 調べる入れ物を、この ID だけに絞る（カンマ区切り）
    [string]$AlsoIgnoreNames,      # 「触らない入れ物」に足す名前（カンマ区切り）
    [int]$SettleSeconds = 30,      # Docker が自分で入れ物を起こし終わるのを待つ。待たないと、起動の途中を「止まっている」と見てしまう
    [int]$DockerWaitSeconds = 600  # Docker が使えるまで待つ最長。起動は数十秒〜数分なので、遅い日でも足りる見込み
)

$ErrorActionPreference = 'Stop'

# PATH から探さない（同じ名前の別のプログラムを先に置かれても、動かさないため）
$DockerExe = 'C:\Program Files\Docker\Docker\resources\bin\docker.exe'
$WslExe = 'C:\Windows\System32\wsl.exe'
$UbuntuCheck = @('-d', 'Ubuntu', '--', 'true')
# 入れ物がつなぐファイルは Ubuntu の中にあるので、Ubuntu が答えるまで待つ。ふつうは数秒なので、最長60秒
$UbuntuWaitSeconds = 60
# Docker と WSL の命令1回を待つ最長。答えが返らないまま、タスクの制限時間（20分）まで止まらないように
$CallLimitSeconds = 60

# Docker の話し相手は、この PC の Docker Desktop に固定する。話し相手を変える環境変数は、このバッチの中だけで消す
$DockerPipe = 'npipe:////./pipe/dockerDesktopLinuxEngine'
foreach ($variable in 'DOCKER_HOST', 'DOCKER_CONTEXT', 'DOCKER_TLS_VERIFY', 'DOCKER_CERT_PATH') {
    Remove-Item -LiteralPath "Env:$variable" -ErrorAction SilentlyContinue
}

# バッチはふつうの権限で動くので、ログはユーザーのフォルダに置く
$LogPath = Join-Path $env:LOCALAPPDATA 'ContainerRecovery\recovery.log'
$RestrictToIds = $PSBoundParameters.ContainsKey('OnlyIds')
$script:LogFailed = $false

function Initialize-Log {
    New-Item -ItemType Directory -Force -Path (Split-Path -Parent $LogPath) | Out-Null
    # 際限なく増えないように、1 MB を超えていたら .1 へ名前を変えて新しく書く（古い .1 は上書き）
    if ((Test-Path -LiteralPath $LogPath) -and (Get-Item -LiteralPath $LogPath).Length -gt 1MB) {
        Move-Item -LiteralPath $LogPath -Destination "$LogPath.1" -Force
    }
}

# 書くのは、入れ物の名前・回数・終了コードだけ。Docker のエラーの文は書かない（IP やパスが入ることがあるため）
function Write-Log([string]$Message) {
    $line = '{0} {1}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss'), $Message
    try {
        Add-Content -LiteralPath $LogPath -Value $line -Encoding UTF8
    } catch {
        # 入れ物を起こすのは続ける。書けなかったことは、終わりの番号に出す
        $script:LogFailed = $true
    }
}

# 引数1つを、Windows の決まり（CommandLineToArgvW）どおりに囲む。
# 引数は1つずつ受け取って囲むだけで、入れ物の名前を埋めて命令を組み立てることはしない
function ConvertTo-CommandLineArgument([string]$Text) {
    if ($Text -and $Text -notmatch '[\s"]') { return $Text }
    $escaped = ($Text -replace '(\\*)"', '$1$1\"') -replace '(\\+)$', '$1$1'
    return '"' + $escaped + '"'
}

# 外の命令を、制限時間つきで動かす。時間内に終わらなければ止めて、失敗として返す
function Invoke-Tool([string]$Exe, [string[]]$Arguments, [double]$TimeoutSeconds) {
    $info = New-Object Diagnostics.ProcessStartInfo
    $info.FileName = $Exe
    $info.Arguments = @($Arguments | ForEach-Object { ConvertTo-CommandLineArgument $_ }) -join ' '
    $info.UseShellExecute = $false
    $info.CreateNoWindow = $true
    $info.RedirectStandardOutput = $true
    $info.RedirectStandardError = $true
    $info.StandardOutputEncoding = New-Object Text.UTF8Encoding($false)
    $process = [Diagnostics.Process]::Start($info)
    $stdout = $process.StandardOutput.ReadToEndAsync()
    $null = $process.StandardError.ReadToEndAsync()  # 読み捨てる（溜まると相手が止まるため）
    $milliseconds = [int][Math]::Ceiling([Math]::Max(0, $TimeoutSeconds) * 1000)
    if (-not $process.WaitForExit($milliseconds)) {
        try { $process.Kill() } catch { }
        return [pscustomobject]@{ Ok = $false; Code = '時間切れ'; Output = @() }
    }
    $process.WaitForExit()  # 出力を読み終えるまで
    $text = $stdout.Result.TrimEnd("`r", "`n")
    $lines = if ($text) { @($text -split "`r?`n") } else { @() }
    return [pscustomobject]@{ Ok = ($process.ExitCode -eq 0); Code = $process.ExitCode; Output = $lines }
}

# Docker の命令は、必ずこの関数から呼ぶ（話し相手の固定と、成否の確認を1か所で守る）。
# 成否は終わりの番号で見る。出力が空かどうかでは判断しない。
$script:LastDockerCode = 0
function Invoke-Docker([string[]]$Arguments, [double]$TimeoutSeconds = $CallLimitSeconds) {
    $result = Invoke-Tool $DockerExe (@('-H', $DockerPipe) + $Arguments) $TimeoutSeconds
    $script:LastDockerCode = $result.Code
    return $result
}

# $Try（残りの秒数を受け取り、成功なら $true）を、上限の秒数の中で繰り返す。
# 命令1回と、次までの待ちを、どちらも残り時間の中に収める（上限を過ぎてから気づくことが無いように）
function Wait-Until([scriptblock]$Try, [double]$LimitSeconds, [double]$IntervalSeconds) {
    $watch = [Diagnostics.Stopwatch]::StartNew()
    while ($true) {
        $left = $LimitSeconds - $watch.Elapsed.TotalSeconds
        if ($left -le 0) { return $false }
        if (& $Try ([Math]::Min($left, $CallLimitSeconds))) { return $true }
        $left = $LimitSeconds - $watch.Elapsed.TotalSeconds
        if ($left -le 0) { return $false }
        Start-Sleep -Milliseconds ([int]([Math]::Min($left, $IntervalSeconds) * 1000))
    }
}

# 読めなかったら $null を返す
function Get-ContainerInfo([string]$Id) {
    $format = '{{.Name}}{{println}}{{.HostConfig.RestartPolicy.Name}}{{println}}{{json .State}}'
    $result = Invoke-Docker @('inspect', '--type', 'container', '--format', $format, $Id)
    if (-not $result.Ok -or $result.Output.Count -lt 3) { return $null }
    $state = $result.Output[2] | ConvertFrom-Json
    return [pscustomobject]@{
        Id            = $Id
        Name          = $result.Output[0].TrimStart('/')
        RestartPolicy = $result.Output[1]
        Status        = $state.Status
        Restarting    = $state.Restarting
        ErrorText     = $state.Error
        ExitCode      = $state.ExitCode
        StartedAt     = $state.StartedAt
    }
}

# ---- 起こす入れ物の決め方（この判断は、ここだけに書く） ----

# 触らない入れ物。ユーザーの常設の決まり「n8n に触らない」（docs/review_premises.md の 2026-12-10）。
# n8n は、今までどおり Docker の再起動の設定（always）だけに任せる。
$IgnoredNames = @('n8n-n8n-1')
if ($AlsoIgnoreNames) { $IgnoredNames += $AlsoIgnoreNames -split ',' }

function Test-ShouldStart([string]$Name, [string]$Status, [string]$RestartPolicy, [string]$ErrorText) {
    $stopped = @('exited', 'created') -contains $Status
    # 自動で起こす設定になっている＝使っている入れ物
    $autoRestart = @('always', 'unless-stopped', 'on-failure') -contains $RestartPolicy
    # エラーの文が残っている＝起動に失敗した。わざと止めた入れ物は、エラーの文が空になる
    $failedToStart = -not [string]::IsNullOrEmpty($ErrorText)
    return ($stopped -and $autoRestart -and $failedToStart -and ($IgnoredNames -notcontains $Name))
}

# ---- 起こす ----

function Start-OneContainer($Container) {
    $attempts = 3
    $lastExitCode = $Container.ExitCode
    for ($attempt = 1; $attempt -le $attempts; $attempt++) {
        # つなぐ先の準備が遅れているときのために、少し間をあけてやり直す
        if ($attempt -gt 1) { Start-Sleep -Seconds 20 }
        Invoke-Docker @('start', $Container.Id) | Out-Null
        $first = Get-ContainerInfo $Container.Id
        # Docker が「うまく起動した」とみなす10秒より、少し長く待ってから確かめる
        Start-Sleep -Seconds 15
        $now = Get-ContainerInfo $Container.Id
        # 再起動を繰り返している最中でも「動いている」の印は立つので、状態と始まった時刻で確かめる
        if ($first -and $now -and $now.Status -eq 'running' -and -not $now.Restarting -and $now.StartedAt -eq $first.StartedAt) {
            Write-Log "起こした: $($Container.Name)（${attempt}回目）"
            return $true
        }
        if ($now) { $lastExitCode = $now.ExitCode }
    }
    Write-Log "起こせなかった: $($Container.Name)（${attempts}回。最後の終了コード $lastExitCode）"
    return $false
}

# 終わりの番号を返す
function Invoke-Recovery {
    $watch = [Diagnostics.Stopwatch]::StartNew()
    $dockerReady = Wait-Until { param($seconds) (Invoke-Docker -Arguments @('info', '--format', '{{.ServerVersion}}') -TimeoutSeconds $seconds).Ok } $DockerWaitSeconds 5
    if (-not $dockerReady) {
        Write-Log "Docker を待ちきれなかった（docker の番号 $script:LastDockerCode）"
        return 2
    }
    Write-Log "Docker が使えるようになった（$([int]$watch.Elapsed.TotalSeconds)秒）"

    $ubuntuReady = Wait-Until { param($seconds) (Invoke-Tool $WslExe $UbuntuCheck $seconds).Ok } $UbuntuWaitSeconds 2
    if (-not $ubuntuReady) {
        Write-Log 'Ubuntu を待ちきれなかった'
        return 2
    }

    Start-Sleep -Seconds $SettleSeconds

    if ($RestrictToIds) {
        $ids = @($OnlyIds -split ',' | Where-Object { $_ })
    } else {
        $list = Invoke-Docker @('ps', '--all', '--quiet', '--no-trunc')
        if (-not $list.Ok) {
            Write-Log "調べられなかった（一覧を取れない。docker の番号 $script:LastDockerCode）"
            return 3
        }
        $ids = @($list.Output | Where-Object { $_ })
    }

    $targets = @()
    foreach ($id in $ids) {
        $container = Get-ContainerInfo $id
        if (-not $container) {
            Write-Log "調べられなかった（入れ物の状態を読めない。docker の番号 $script:LastDockerCode）"
            return 3
        }
        if (Test-ShouldStart $container.Name $container.Status $container.RestartPolicy $container.ErrorText) {
            $targets += $container
        }
    }

    if ($targets.Count -eq 0) {
        Write-Log '起こすものは無かった'
        return 0
    }

    $started = 0
    $failed = 0
    foreach ($container in $targets) {
        # 1個が起こせなくても、残りは続けて起こす
        try {
            $ok = Start-OneContainer $container
        } catch {
            Write-Log "起こせなかった: $($container.Name)（思わぬエラー $($_.Exception.GetType().Name)）"
            $ok = $false
        }
        if ($ok) { $started++ } else { $failed++ }
    }
    Write-Log "まとめ: 起こした ${started}個・起こせなかった ${failed}個"
    if ($failed -gt 0) { return 1 }
    return 0
}

function Invoke-Main {
    try { Initialize-Log } catch { $script:LogFailed = $true }
    Write-Log '開始'
    try {
        $exitCode = Invoke-Recovery
    } catch {
        Write-Log "調べられなかった（思わぬエラー $($_.Exception.GetType().Name)）"
        $exitCode = 3
    }
    # ログが欠けた実行を、タスクの「最後の結果」で成功と見ないように、10 を足す
    if ($script:LogFailed) { $exitCode += 10 }
    # どの終わり方でも、最後の行に番号を書く（タスクの「最後の結果」と突き合わせるため）
    Write-Log "終わり: 番号 $exitCode"
    if ($script:LogFailed -and $exitCode -lt 10) { $exitCode += 10 }  # 最後の行だけを書けなかったとき
    return $exitCode
}

# 「. ファイル名」で読み込んだときは、関数を用意するだけで何もしない（試しで使う）
if ($MyInvocation.InvocationName -ne '.') { exit (Invoke-Main) }
