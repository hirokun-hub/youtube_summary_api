# 導入のスクリプト（設計書 002）。管理者として開いた PowerShell で、手順書の命令のかたまりが呼ぶ。
#
# 命令のかたまりが、確かめ済みの2つのファイルを staging に置いてから、staging のこのスクリプトを動かす。
# すること：
#   1. staging の2つのファイルを、タスクが動かす場所へ置く（途中で失敗したら、2つとも前の状態に戻す）
#   2. C:\Scripts の持ち主と権限を締める（SSH のバッチを、管理者だけが書き換えられるようにする）
#   3. ログオンのたびに Start-FailedContainers.ps1 を「ふつうの権限」で動かすタスクを登録する
# しないこと：Docker Desktop の設定、SSH のバッチの中身とタスク、ファイアウォール、Tailscale、n8n は触らない。
# 2回動かしても同じ結果になる。このファイルは「UTF-8・BOM つき」で保存する。

$ErrorActionPreference = 'Stop'

$InstallDir = 'C:\Program Files\ContainerRecovery'
$BatchName = 'Start-FailedContainers.ps1'
$InstallerName = 'Install-ContainerRecovery.ps1'
$StageDir = Join-Path $InstallDir 'staging'
$PreviousDir = Join-Path $InstallDir 'previous'
$ScriptsDir = 'C:\Scripts'
$BackupDir = Join-Path $InstallDir 'backup'
$TaskName = 'Docker Failed Container Recovery'
$Icacls = "$env:SystemRoot\System32\icacls.exe"

# 名前ではなく SID で指す（日本語の Windows でも同じに動くように）
$AdminsSid = 'S-1-5-32-544'
$SystemSid = 'S-1-5-18'
$UsersSid = 'S-1-5-32-545'
$AuthenticatedUsersSid = 'S-1-5-11'
$TrustedInstallerSid = 'S-1-5-80-956008885-3418522649-1831038044-1853292631-2271478464'
# 書き込み・追記・削除・許可の書き換え・持ち主の書き換え（「汎用の書き込み」「汎用のすべて」も含む）
$WriteRights = 0x500D0156
$FullControl = 0x1F01FF
$ReadAndExecute = 0x1200A9

function Test-IsAdmin {
    $principal = [Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()
    return $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
}

function Get-OwnerSid([string]$Path) {
    return (Get-Acl -LiteralPath $Path).GetOwner([Security.Principal.SecurityIdentifier]).Value
}

function Get-AccessRules([string]$Path) {
    return (Get-Acl -LiteralPath $Path).GetAccessRules($true, $true, [Security.Principal.SecurityIdentifier])
}

# 本物のファイル・フォルダで、持ち主が管理者側、管理者でない相手に書き込みの許可が無いか
function Test-AdminOnly([string]$Path) {
    $admins = @($AdminsSid, $SystemSid, $TrustedInstallerSid)
    $item = Get-Item -LiteralPath $Path -Force
    if ($item.Attributes -match 'ReparsePoint') { return $false }
    if ($admins -notcontains (Get-OwnerSid $Path)) { return $false }
    foreach ($rule in Get-AccessRules $Path) {
        $who = $rule.IdentityReference.Value
        # S-1-3-0（CREATOR OWNER）は、これから作る人への許可の型で、今の誰かへの許可ではない
        if ($rule.AccessControlType -ne 'Allow' -or $who -eq 'S-1-3-0' -or $admins -contains $who) { continue }
        if ([int]$rule.FileSystemRights -band $WriteRights) { return $false }
    }
    return $true
}

# ---- スクリプトを置く ----

function Get-Sha([string]$Path) {
    if (-not (Test-Path -LiteralPath $Path)) { return '' }
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
}

# 確かめ済みの $From から $To へ、$Names のファイルを置く。前のファイルは $Previous に控える。
# 途中で失敗したら、すべてを置く前の状態（無かったファイルは無い状態）に戻して止まる
function Publish-Files([string]$From, [string]$To, [string]$Previous, [string[]]$Names) {
    New-Item -ItemType Directory -Force -Path $Previous | Out-Null
    $before = @{}
    foreach ($name in $Names) {
        $target = Join-Path $To $name
        $saved = Join-Path $Previous $name
        $before[$name] = Get-Sha $target
        if (Test-Path -LiteralPath $saved) { Remove-Item -LiteralPath $saved -Force }
        if ($before[$name]) { Copy-Item -LiteralPath $target -Destination $saved }
    }
    try {
        foreach ($name in $Names) {
            Copy-Item -LiteralPath (Join-Path $From $name) -Destination (Join-Path $To $name) -Force
            if ((Get-Sha (Join-Path $To $name)) -ne (Get-Sha (Join-Path $From $name))) { throw "$name を置けませんでした" }
        }
    } catch {
        Write-Host "失敗しました: $($_.Exception.Message)" -ForegroundColor Red
        foreach ($name in $Names) {
            $target = Join-Path $To $name
            if ((Get-Sha $target) -eq $before[$name]) { continue }
            try {
                if ($before[$name]) { Copy-Item -LiteralPath (Join-Path $Previous $name) -Destination $target -Force }
                else { Remove-Item -LiteralPath $target -Force }
            } catch {
                Write-Host "$name を戻せません: $($_.Exception.Message)"
            }
        }
        $different = @($Names | Where-Object { (Get-Sha (Join-Path $To $_)) -ne $before[$_] })
        if ($different.Count -eq 0) {
            Write-Host '置く前のファイルに戻しました'
        } else {
            Write-Host "戻しきれませんでした。次のファイルが違います：$($different -join ' / ')" -ForegroundColor Red
        }
        throw 'スクリプトを置けませんでした'
    }
}

# ---- C:\Scripts の持ち主と権限 ----

function Get-TreeItems([string]$Root) {
    return @(Get-Item -LiteralPath $Root -Force) + @(Get-ChildItem -LiteralPath $Root -Force -Recurse)
}

function Invoke-Icacls([string[]]$Arguments) {
    $ErrorActionPreference = 'Continue'
    $global:LASTEXITCODE = -1
    $output = & $Icacls @Arguments 2>&1
    if ($global:LASTEXITCODE -ne 0) {
        throw "icacls が失敗しました（番号 $global:LASTEXITCODE）: $(($output | ForEach-Object { "$_" }) -join ' ')"
    }
}

# icacls /save の控えは「パスの行・許可の行」の繰り返し。パス → 許可 の表にする
function Read-AclList([string]$File) {
    $lines = @(Get-Content -LiteralPath $File -Encoding Unicode | Where-Object { $_ })
    if ($lines.Count -lt 2 -or $lines.Count % 2 -ne 0) { throw "許可の控えが読めません: $File" }
    $list = @{}
    for ($i = 0; $i -lt $lines.Count; $i += 2) {
        if ($lines[$i + 1] -notlike 'D:*') { throw "許可の控えの形が違います: $File" }
        $list[$lines[$i]] = $lines[$i + 1]
    }
    return $list
}

function Read-OwnerList([string]$File) {
    $rows = @(Import-Csv -LiteralPath $File -Encoding UTF8)
    if ($rows.Count -eq 0 -or @($rows | Where-Object { $_.Owner -notlike 'S-1-*' -or -not $_.Path }).Count -gt 0) {
        throw "持ち主の控えが読めません: $File"
    }
    return $rows
}

# 直す前の状態を控える。最初の控えが「導入の前」なので、2回目は上書きしない。
# 控えが2つともそろって読み返せなければ、例外で止まる（何も変えない）
function Save-Backup([string]$Target, [string]$Directory) {
    $aclFile = Join-Path $Directory 'acl.txt'
    $ownerFile = Join-Path $Directory 'owners.csv'
    if (-not (Test-Path -LiteralPath $aclFile) -and -not (Test-Path -LiteralPath $ownerFile)) {
        New-Item -ItemType Directory -Force -Path $Directory | Out-Null
        # 作りかけを本物の控えと取り違えないように、別の名前で作って、読めてから名前を変える
        Invoke-Icacls $Target, '/save', "$aclFile.new", '/T'
        Get-TreeItems $Target |
            ForEach-Object { [pscustomobject]@{ Owner = (Get-OwnerSid $_.FullName); Path = $_.FullName } } |
            Export-Csv -LiteralPath "$ownerFile.new" -NoTypeInformation -Encoding UTF8
        Read-AclList "$aclFile.new" | Out-Null
        Read-OwnerList "$ownerFile.new" | Out-Null
        Move-Item -LiteralPath "$aclFile.new" -Destination $aclFile -Force
        Move-Item -LiteralPath "$ownerFile.new" -Destination $ownerFile -Force
    }
    Read-AclList $aclFile | Out-Null
    Read-OwnerList $ownerFile | Out-Null
}

# 「直したあと」と違うものを返す（何も返さなければ、一致）
function Get-LockProblems([string]$Target, [string]$OwnerSid) {
    if (-not (Get-Acl -LiteralPath $Target).AreAccessRulesProtected) { "$Target（親からの引き継ぎが残っている）" }
    foreach ($item in Get-TreeItems $Target) {
        $path = $item.FullName
        if ((Get-OwnerSid $path) -ne $OwnerSid) { "$path（持ち主）" }
        $admins = $false
        $system = $false
        $users = $false
        $extra = $false
        foreach ($rule in Get-AccessRules $path) {
            $who = $rule.IdentityReference.Value
            $rights = [int]$rule.FileSystemRights
            $onThisItem = -not ($rule.PropagationFlags -match 'InheritOnly')
            $full = $onThisItem -and (($rights -band $FullControl) -eq $FullControl)
            if ($rule.AccessControlType -ne 'Allow') { $extra = $true }
            elseif ($who -eq $AdminsSid) { if ($full) { $admins = $true } }
            elseif ($who -eq $SystemSid) { if ($full) { $system = $true } }
            elseif ($who -eq $UsersSid) {
                if ($rights -band $WriteRights) { $extra = $true }
                elseif ($onThisItem -and (($rights -band $ReadAndExecute) -eq $ReadAndExecute)) { $users = $true }
            }
            else { $extra = $true }
        }
        if ($extra -or -not ($admins -and $system -and $users)) { "$path（許可）" }
    }
}

# 控えから戻して、控えと違うものを返す（何も返さなければ、元どおり）
function Restore-Backup([string]$Target, [string]$Directory) {
    $before = Read-AclList (Join-Path $Directory 'acl.txt')
    $owners = Read-OwnerList (Join-Path $Directory 'owners.csv')
    $parent = Split-Path -Parent $Target
    # 許可を先に、親から順に戻す。1つ失敗しても残りは続け、最後にまとめて読んで確かめる
    # （icacls /restore は特別な特権が要り、導入の前に試せないので、控えの文字をそのまま書き戻す）
    foreach ($key in ($before.Keys | Sort-Object Length)) {
        try {
            $item = Get-Item -LiteralPath (Join-Path $parent $key) -Force
            $acl = $item.GetAccessControl('Access')
            $acl.SetSecurityDescriptorSddlForm($before[$key], 'Access')
            $item.SetAccessControl($acl)
        } catch {
            Write-Host "$key の許可を戻せません: $($_.Exception.Message)"
        }
    }
    foreach ($row in $owners) {
        if ((Get-OwnerSid $row.Path) -ne $row.Owner) {
            try { Invoke-Icacls $row.Path, '/setowner', "*$($row.Owner)" } catch { Write-Host $_.Exception.Message }
        }
    }
    $nowFile = Join-Path $Directory 'now.txt'
    Invoke-Icacls $Target, '/save', $nowFile, '/T'
    $now = Read-AclList $nowFile
    Remove-Item -LiteralPath $nowFile -Force
    foreach ($key in $before.Keys) {
        if ($now[$key] -ne $before[$key]) { "$key（許可）" }
    }
    foreach ($row in $owners) {
        if ((Get-OwnerSid $row.Path) -ne $row.Owner) { "$($row.Path)（持ち主）" }
    }
}

function Protect-Folder([string]$Target, [string]$Directory, [string]$OwnerSid) {
    if (@(Get-LockProblems $Target $OwnerSid).Count -eq 0) {
        Write-Host "$Target は、すでに締まっています"
        return
    }
    # リンクがあると、中をまとめて直すときに別の場所まで変えてしまうので、何も変えずに止まる
    $links = @(Get-TreeItems $Target | Where-Object { $_.Attributes -match 'ReparsePoint' })
    if ($links.Count -gt 0) { throw "$Target の中にリンクがあります。何も変えていません: $($links[0].FullName)" }
    Save-Backup $Target $Directory

    try {
        Invoke-Icacls $Target, '/setowner', "*$OwnerSid", '/T'
        # 親からの引き継ぎを切り、今ある許可を写して残してから、「ログオンした誰でも」の許可を取り除く
        Invoke-Icacls $Target, '/inheritance:d'
        Invoke-Icacls $Target, '/remove:g', "*$AuthenticatedUsersSid", '/T'
        $problems = @(Get-LockProblems $Target $OwnerSid)
        if ($problems.Count -gt 0) { throw "直したあとの形が違います: $($problems -join ' / ')" }
    } catch {
        Write-Host "失敗しました: $($_.Exception.Message)" -ForegroundColor Red
        Write-Host '持ち主と許可を、控えから戻します'
        $different = @(Restore-Backup $Target $Directory)
        if ($different.Count -eq 0) {
            Write-Host '元に戻しました'
        } else {
            Write-Host '戻しきれませんでした。次のファイルが違います：' -ForegroundColor Red
            $different | ForEach-Object { Write-Host "  $_" }
        }
        throw "$Target の持ち主と権限を締められませんでした"
    }
}

# ---- タスク ----

function New-RecoveryTaskDefinition {
    $user = [Security.Principal.WindowsIdentity]::GetCurrent().Name
    $arguments = "-NoProfile -ExecutionPolicy Bypass -File `"$InstallDir\$BatchName`""
    return @{
        TaskName  = $TaskName
        Action    = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument $arguments
        Trigger   = New-ScheduledTaskTrigger -AtLogOn -User $user
        # Limited＝管理者の権限を使わない
        Principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited
        # 20分＝Docker の待ち10分＋入れ物を起こす時間。動いている間は、新しく始めない
        Settings  = New-ScheduledTaskSettingsSet -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -MultipleInstances IgnoreNew -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
    }
}

# ---- ここから本体 ----

# 「. ファイル名」で読み込んだときは、関数を用意するだけで何もしない（試しで使う）
if ($MyInvocation.InvocationName -eq '.') { return }

if (-not (Test-IsAdmin)) {
    Write-Host '管理者として開いた PowerShell で動かしてください。何も変えていません。'
    exit 1
}
# 手順書の命令のかたまりでも確かめているが、ここでもう一度確かめる
if ($PSScriptRoot -ne $StageDir -or
    -not (Test-AdminOnly $InstallDir) -or
    -not (Test-AdminOnly $StageDir) -or
    -not (Test-AdminOnly $PSCommandPath) -or
    -not (Test-AdminOnly (Join-Path $StageDir $BatchName))) {
    Write-Host '置き場所が安全ではありません。何も変えていません。' -ForegroundColor Red
    exit 1
}

$steps = @("スクリプトを $InstallDir に置く", "$ScriptsDir の持ち主と権限を締める", "タスク「$TaskName」を登録する")
$done = 0
try {
    Publish-Files $StageDir $InstallDir $PreviousDir @($BatchName, $InstallerName)
    $done = 1
    Protect-Folder $ScriptsDir $BackupDir $AdminsSid
    $done = 2
    $task = New-RecoveryTaskDefinition
    Register-ScheduledTask @task -Force | Out-Null
    $done = 3
} catch {
    Write-Host "失敗しました: $($_.Exception.Message)" -ForegroundColor Red
    for ($i = 0; $i -lt $steps.Count; $i++) {
        $mark = if ($i -lt $done) { '済んだ' } else { '済んでいない' }
        Write-Host "  [$mark] $($steps[$i])"
    }
    Write-Host '何も続けずに、この画面の文字をそのまま伝えてください。'
    exit 1
}

$steps | ForEach-Object { Write-Host "  [済んだ] $_" }
Write-Host '導入が終わりました' -ForegroundColor Green
