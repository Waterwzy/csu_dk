#requires -Version 5.1
<#
.SYNOPSIS
  csu-dk 数据备份 / 恢复脚本（SQLite 在线备份，服务运行中也能安全备份）。
.DESCRIPTION
  备份内容（数据目录实际位置可用 -DataDir 指定，默认 <仓库根>\data）：
    - csu_dk.db            SQLite 数据库，用 python sqlite3 的 backup API 做在线快照，
                           同时做 PRAGMA integrity_check 校验； 
    - master.key           加密主密钥，解密数据库里保存的学号密码全靠它，必须成对备份；
    - buildings.learned.json  楼栋坐标学习缓存（存在才备份）。
  每次备份写入 <BackupRoot>\yyyyMMdd-HHmmss\ 目录，并生成 manifest.txt（含 SHA256）。
  保留策略：删除超过 -KeepDays 天的备份，且最多保留最近 -KeepDays 份。
  恢复（-Restore <备份目录>）：要求服务已停止，自动把当前 data 另存为 pre-restore-*， 
  然后还原 csu_dk.db / master.key / buildings.learned.json。 
  退出码：成功 0；失败非 0，且错误写到 stderr。 
.PARAMETER RepoRoot
  仓库根目录。默认取环境变量 CSU_DK_REPO_ROOT，否则按本脚本位置推导。
.PARAMETER BackupRoot
  备份根目录，默认 D:\Backups\csu-dk（没有 D 盘时请显式指定别的路径）。 
.PARAMETER KeepDays
  备份保留天数与保留份数，默认 14。 
.PARAMETER DataDir
  数据目录；默认 <RepoRoot>\data。如果 .env 里改过 CSU_DK_DATA_DIR，需要传这个参数。 
.PARAMETER Restore
  恢复模式：指定一个备份目录（含 csu_dk.db 与 master.key）。执行前必须停止服务。
.PARAMETER ServiceName
  用来检查服务是否已停止的 Windows 服务名，默认 csu-dk。 
.PARAMETER Port
  用来检查是否还有前台实例在跑的端口，默认 8443。 
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\backup.ps1
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\backup.ps1 -Restore 'D:\Backups\csu-dk\20261201-120000'
.NOTES
  注册每日自动备份（管理员 PowerShell 执行；默认每天 12:30，以 SYSTEM 账户运行）：
    $RepoRoot = 'D:\csu_dk'
    $backupScript = Join-Path $RepoRoot 'deploy\windows\backup.ps1'
    $backupAction    = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -ExecutionPolicy Bypass -File "{0}"' -f $backupScript)
    $backupTrigger   = New-ScheduledTaskTrigger -Daily -At '12:30'
    $backupPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
    Register-ScheduledTask -TaskName 'csu-dk-backup' -Action $backupAction -Trigger $backupTrigger -Principal $backupPrincipal -Description 'csu-dk 每日数据备份' -Force
  撤销每日备份任务： 
    Unregister-ScheduledTask -TaskName 'csu-dk-backup' -Confirm:$false
  也可以随时手动执行一次：
    powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\backup.ps1
#>
param(
    [string]$RepoRoot = $(if ($env:CSU_DK_REPO_ROOT) { $env:CSU_DK_REPO_ROOT } elseif ($PSScriptRoot) { Join-Path $PSScriptRoot '..\..' } else { (Get-Location).Path }),
    [string]$BackupRoot = 'D:\Backups\csu-dk',
    [int]$KeepDays = 14,
    [string]$DataDir = '',
    [string]$Restore = '',
    [string]$ServiceName = 'csu-dk',
    [int]$Port = 8443
)

# ==== UTF-8 引导（Windows PowerShell 5.1 兼容）====
# 本文件以 UTF-8 无 BOM 保存；旧版 PowerShell 在中文代码页下会把无 BOM 脚本按 
# ANSI 解码，中文提示会乱码。这里检测到该环境时用 UTF-8 重新读取并执行本文件。 
if (-not $env:CSU_DK_UTF8_REEXEC -and $PSCommandPath -and
    $PSVersionTable.PSVersion.Major -lt 6 -and
    [System.Text.Encoding]::Default.CodePage -ne 65001) {
    $env:CSU_DK_UTF8_REEXEC = '1'
    try {
        $text = [System.Text.Encoding]::UTF8.GetString([System.IO.File]::ReadAllBytes($PSCommandPath))
        $sb = [ScriptBlock]::Create($text)
        $forward = @{
            RepoRoot = $RepoRoot; BackupRoot = $BackupRoot; KeepDays = $KeepDays; DataDir = $DataDir
            Restore = $Restore; ServiceName = $ServiceName; Port = $Port
        }
        & $sb @forward
        exit $LASTEXITCODE
    } finally {
        Remove-Item Env:\CSU_DK_UTF8_REEXEC -ErrorAction SilentlyContinue
    }
}

function Write-Err([string]$Text) {
    [Console]::Error.WriteLine("[备份失败] " + $Text)
}

function Fail([string]$Text) {
    Write-Err $Text
    exit 1
}

function Get-FileSha256([string]$Path) {
    return (Get-FileHash -LiteralPath $Path -Algorithm SHA256).Hash
}

# 用仓库虚拟环境里的 python 调用 sqlite3 的 backup API 做在线备份。
function Backup-Database([string]$Source, [string]$Destination) {
    $code = 'import sqlite3,sys; src=sqlite3.connect(sys.argv[1],timeout=30); dst=sqlite3.connect(sys.argv[2],timeout=30); src.backup(dst); ok=dst.execute(''PRAGMA integrity_check'').fetchone()[0]; dst.close(); src.close(); print(ok); sys.exit(0 if ok==''ok'' else 1)'
    $output = & $pythonExe -c $code $Source $Destination 2>&1
    $text = (($output | Out-String).Trim())
    if ($LASTEXITCODE -ne 0) {
        Fail ("sqlite 在线备份失败（退出码 {0}）：{1} " -f $LASTEXITCODE, $text)
    }
    if ($text -notmatch '^ok') {
        Fail ("sqlite integrity_check 未通过：{0} " -f $text)
    }
}

function Remove-OldBackups {
    $backups = @(Get-ChildItem -LiteralPath $BackupRoot -Directory -ErrorAction SilentlyContinue |
        Where-Object { $_.Name -match '^\d{8}-\d{6}$' } | Sort-Object Name -Descending)
    if ($backups.Count -eq 0) { return @() }
    $cutoff = (Get-Date).AddDays(-$KeepDays)
    $removed = @()
    $index = 0
    foreach ($item in $backups) {
        $index++
        if (($item.LastWriteTime -lt $cutoff) -or ($index -gt $KeepDays)) {
            Remove-Item -LiteralPath $item.FullName -Recurse -Force -ErrorAction SilentlyContinue
            $removed += $item.Name
        }
    }
    return $removed
}

function Invoke-Restore([string]$RestoreDir) {
    $RestoreDir = [System.IO.Path]::GetFullPath($RestoreDir).TrimEnd('\', '/')
    if (-not (Test-Path -LiteralPath $RestoreDir -PathType Container)) {
        Fail ("恢复目录不存在：{0} " -f $RestoreDir)
    }
    $srcDb = Join-Path $RestoreDir 'csu_dk.db'
    $srcKey = Join-Path $RestoreDir 'master.key'
    if (-not (Test-Path -LiteralPath $srcDb)) {
        Fail ("恢复目录里没有 csu_dk.db：{0} " -f $RestoreDir)
    }
    if (-not (Test-Path -LiteralPath $srcKey)) {
        Fail ("恢复目录里没有 master.key：{0}；必须和数据库成对恢复，请换一个完整备份。 " -f $RestoreDir)
    }
    try {
        $keyText = ([System.IO.File]::ReadAllText($srcKey, [System.Text.Encoding]::UTF8)).Trim()
        $keyBytes = [Convert]::FromBase64String($keyText)
    } catch {
        Fail ("master.key 不是合法的 base64 文本：{0} " -f $srcKey)
    }
    if ($keyBytes.Length -ne 32) {
        Fail ("master.key 应为 32 字节（base64 44 字符），实际 {0} 字节；备份可能不完整。 " -f $keyBytes.Length)
    }

    # 恢复前必须确认服务/前台进程已停止，否则数据库可能被覆盖到一半。
    $svc = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
    if ($svc -and $svc.Status -ne 'Stopped') {
        Fail ("服务 {0} 还在运行（状态：{1}）。请先停止：nssm stop {0} 或 Stop-ScheduledTask -TaskName {0}，确认停止后再恢复。 " -f $ServiceName, $svc.Status)
    }
    $listener = $null
    try {
        $listener = Get-NetTCPConnection -LocalPort $Port -State Listen -ErrorAction SilentlyContinue
    } catch {
        $listener = $null
    }
    if ($listener) {
        $ownerPid = ($listener | Select-Object -First 1).OwningProcess
        Fail ("端口 {0} 仍有进程在监听（PID：{1}），可能是手动前台运行的实例；请先结束它再恢复。 " -f $Port, $ownerPid)
    }

    if (-not (Test-Path -LiteralPath $DataDir -PathType Container)) {
        New-Item -ItemType Directory -Force -Path $DataDir -ErrorAction Stop | Out-Null
    }

    # 恢复前把当前 data 再留一份底，避免恢复错了没法回头。 
    if (Test-Path -LiteralPath $dbPath) {
        $safetyDir = Join-Path $BackupRoot ('pre-restore-' + $stamp)
        New-Item -ItemType Directory -Force -Path $safetyDir -ErrorAction Stop | Out-Null
        Backup-Database $dbPath (Join-Path $safetyDir 'csu_dk.db')
        if (Test-Path -LiteralPath $keyPath) {
            Copy-Item -LiteralPath $keyPath -Destination $safetyDir -Force -ErrorAction Stop
        }
        if (Test-Path -LiteralPath $learnedPath) {
            Copy-Item -LiteralPath $learnedPath -Destination $safetyDir -Force -ErrorAction Stop
        }
        Write-Host ("已把恢复前的当前数据另存到：{0} " -f $safetyDir)
    }

    # 旧数据库的 -wal/-shm 不能带到新数据库上。
    foreach ($stale in @(($dbPath + '-wal'), ($dbPath + '-shm'))) {
        if (Test-Path -LiteralPath $stale) {
            Remove-Item -LiteralPath $stale -Force -ErrorAction Stop
        }
    }
    Copy-Item -LiteralPath $srcDb -Destination $dbPath -Force -ErrorAction Stop
    Copy-Item -LiteralPath $srcKey -Destination $keyPath -Force -ErrorAction Stop
    $srcLearned = Join-Path $RestoreDir 'buildings.learned.json'
    if (Test-Path -LiteralPath $srcLearned) {
        Copy-Item -LiteralPath $srcLearned -Destination $learnedPath -Force -ErrorAction Stop
    }

    Write-Host ""
    Write-Host "==== 恢复完成 ==== "
    Write-Host ("  数据库：{0} " -f $dbPath)
    Write-Host ("  主密钥：{0} " -f $keyPath)
    Write-Host "下一步：启动服务，浏览器打开 http://127.0.0.1:8443/，确认能看到原有账号和打卡记录。 "
    Write-Host ("  启动：nssm start {0}（NSSM 服务）或 Start-ScheduledTask -TaskName {0}（任务计划） " -f $ServiceName)
    Write-Host "提示：master.key 与 csu_dk.db 必须来自同一次备份，混用会导致账号密码无法解密。 "
}

# ============================ 主流程 ============================
$stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
try {
    $RepoRoot = [System.IO.Path]::GetFullPath($RepoRoot).TrimEnd('\', '/')
    if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot 'app\__main__.py'))) {
        Fail ("找不到仓库根目录（缺少 app\__main__.py）：{0}；请用 -RepoRoot 指定仓库根。 " -f $RepoRoot)
    }
    $pythonExe = Join-Path $RepoRoot '.venv\Scripts\python.exe'
    if (-not (Test-Path -LiteralPath $pythonExe)) {
        Fail ("找不到虚拟环境解释器：{0}；请先在仓库根执行 uv sync。 " -f $pythonExe)
    }

    if (-not $DataDir) {
        $DataDir = Join-Path $RepoRoot 'data'
    } else {
        $DataDir = [System.IO.Path]::GetFullPath($DataDir)
    }
    $dbPath = Join-Path $DataDir 'csu_dk.db'
    $keyPath = Join-Path $DataDir 'master.key'
    $learnedPath = Join-Path $DataDir 'buildings.learned.json'
    $BackupRoot = [System.IO.Path]::GetFullPath($BackupRoot)

    if ($Restore) {
        Invoke-Restore $Restore
        exit 0
    }

    if ($KeepDays -lt 1) {
        Fail "KeepDays 必须是大于等于 1 的整数。 "
    }
    if (-not (Test-Path -LiteralPath $dbPath)) {
        Fail ("找不到数据库文件：{0}；服务是否还从未启动过？ " -f $dbPath)
    }
    if (-not (Test-Path -LiteralPath $keyPath)) {
        Fail ("找不到主密钥：{0}；没有 master.key 的备份无法解密账号密码，已停止备份。 " -f $keyPath)
    }

    if (-not (Test-Path -LiteralPath $BackupRoot -PathType Container)) {
        New-Item -ItemType Directory -Force -Path $BackupRoot -ErrorAction Stop | Out-Null
    }
    $targetDir = Join-Path $BackupRoot $stamp
    New-Item -ItemType Directory -Force -Path $targetDir -ErrorAction Stop | Out-Null

    Write-Host ("开始备份：{0} → {1} " -f $DataDir, $targetDir)
    Backup-Database $dbPath (Join-Path $targetDir 'csu_dk.db')
    Copy-Item -LiteralPath $keyPath -Destination (Join-Path $targetDir 'master.key') -Force -ErrorAction Stop
    if (Test-Path -LiteralPath $learnedPath) {
        Copy-Item -LiteralPath $learnedPath -Destination (Join-Path $targetDir 'buildings.learned.json') -Force -ErrorAction Stop
    }

    # 备份清单（UTF-8 无 BOM）：记录来源、时间与 SHA256，恢复前可以核对。 
    $manifest = @(
        '# csu-dk Windows 单机版数据备份 ',
        '',
        ('生成时间 : {0}' -f (Get-Date -Format 'yyyy-MM-dd HH:mm:ss zzz')),
        ('主机名   : {0}' -f $env:COMPUTERNAME),
        ('仓库根   : {0}' -f $RepoRoot),
        ('数据目录 : {0}' -f $DataDir),
        '',
        '文件（大小 字节 / SHA256）： '
    )
    foreach ($name in @('csu_dk.db', 'master.key', 'buildings.learned.json')) {
        $item = Join-Path $targetDir $name
        if (Test-Path -LiteralPath $item) {
            $manifest += ('  {0}  {1}  {2}' -f $name, (Get-Item -LiteralPath $item).Length, (Get-FileSha256 $item))
        }
    }
    $manifest += @(
        '',
        '注意：csu_dk.db 与 master.key 必须成对保管；丢失 master.key 后， ',
        '      数据库里加密保存的学号密码将无法解密，只能重新录入账号。 ',
        '      备份目录含敏感数据，请放在加密盘（BitLocker）并限制访问权限。 ',
        ''
    )
    $manifestPath = Join-Path $targetDir 'manifest.txt'
    [System.IO.File]::WriteAllText($manifestPath, (($manifest -join "`r`n") + "`r`n"), (New-Object System.Text.UTF8Encoding($false)))

    $removed = @(Remove-OldBackups)
    Write-Host ""
    Write-Host "==== 备份完成 ==== "
    Write-Host ("  备份目录：{0} " -f $targetDir)
    Write-Host ("  数据库  ：{0} 字节 " -f (Get-Item -LiteralPath (Join-Path $targetDir 'csu_dk.db')).Length)
    Write-Host ("  主密钥  ：{0} " -f (Join-Path $targetDir 'master.key'))
    Write-Host ("  清单    ：{0} " -f $manifestPath)
    if ($removed.Count -gt 0) {
        Write-Host ("  清理    ：删除了 {0} 份旧备份（{1}） " -f $removed.Count, ($removed -join ', '))
    }
    Write-Host ("  保留策略：删除超过 {0} 天的备份，且最多保留最近 {0} 份。 " -f $KeepDays)
    $scriptPath = Join-Path $RepoRoot 'deploy\windows\backup.ps1'
    Write-Host ""
    Write-Host "恢复演练（先停止服务再执行）： "
    Write-Host ("  powershell -NoProfile -ExecutionPolicy Bypass -File '{0}' -Restore '{1}' " -f $scriptPath, $targetDir)
    exit 0
} catch {
    Fail ("未预期的错误：{0} " -f $_.Exception.Message)
}
