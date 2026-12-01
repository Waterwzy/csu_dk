#requires -Version 5.1
<#
.SYNOPSIS
  不用 NSSM 的备选方案：用任务计划程序让 csu-dk 开机自启。 
.DESCRIPTION
  单机 Windows 部署的备选方案（首选是 install-service.ps1 + NSSM）。脚本完成： 
    1. 校验管理员权限、仓库根目录、deploy\windows\run-service.cmd； 
    2. 用 Register-ScheduledTask 新建开机任务：SYSTEM 账户、最高权限、
       启动后延迟 30 秒、失败自动重启（每 1 分钟，最多 999 次）、不限运行时长；
    3. 立即启动任务并检查状态，打印验证命令与撤销命令。
  任务执行的是 deploy\windows\run-service.cmd，日志在 <仓库根>\logs\service.log。 
  需要管理员权限。加 -DryRun 可以只检查并打印将要注册的任务（不需要管理员）。
.PARAMETER RepoRoot
  仓库根目录。默认取环境变量 CSU_DK_REPO_ROOT，否则按本脚本位置推导。
.PARAMETER TaskName
  任务计划名称，默认 csu-dk。 
.PARAMETER DryRun
  只检查并打印将注册的任务参数，不实际创建或启动任务。
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install-task.ps1
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install-task.ps1 -TaskName csu-dk-boot -DryRun
#>
param(
    [string]$RepoRoot = $(if ($env:CSU_DK_REPO_ROOT) { $env:CSU_DK_REPO_ROOT } elseif ($PSScriptRoot) { Join-Path $PSScriptRoot '..\..' } else { (Get-Location).Path }),
    [string]$TaskName = 'csu-dk',
    [switch]$DryRun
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
        $forward = @{ RepoRoot = $RepoRoot; TaskName = $TaskName }
        if ($DryRun) { $forward['DryRun'] = $true }
        & $sb @forward
        exit $LASTEXITCODE
    } finally {
        Remove-Item Env:\CSU_DK_UTF8_REEXEC -ErrorAction SilentlyContinue
    }
}

function Write-Err([string]$Text) {
    [Console]::Error.WriteLine("[错误] " + $Text)
}

function Fail([string]$Text) {
    Write-Err $Text
    exit 1
}

Write-Host ""
Write-Host "==== csu-dk 开机任务安装（任务计划程序） ==== "

# ---- 1. 管理员权限 ----
$identity = [Security.Principal.WindowsIdentity]::GetCurrent()
$principal = New-Object Security.Principal.WindowsPrincipal($identity)
$isAdmin = $principal.IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
if (-not $isAdmin) {
    if (-not $DryRun) {
        Fail "需要管理员权限：请右键 Windows PowerShell 并选择「以管理员身份运行」后再执行本脚本；如只想检查，可加 -DryRun。 "
    }
    Write-Host "[提示] 当前不是管理员，-DryRun 只做检查、不修改系统。 "
}

# ---- 2. 仓库根与启动脚本 ----
$RepoRoot = [System.IO.Path]::GetFullPath($RepoRoot).TrimEnd('\', '/')
if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot 'app\__main__.py'))) {
    Fail ("找不到仓库根目录（缺少 app\__main__.py）：{0} ；请用 -RepoRoot 指定仓库根。 " -f $RepoRoot)
}
$runService = Join-Path $RepoRoot 'deploy\windows\run-service.cmd'
if (-not (Test-Path -LiteralPath $runService)) {
    Fail ("找不到启动脚本：{0} " -f $runService)
}
Write-Host ("仓库根：{0} " -f $RepoRoot)
Write-Host ("启动脚本：{0} " -f $runService)

# ---- 3. .env 检查（只警告）----
$envFile = Join-Path $RepoRoot '.env'
if (-not (Test-Path -LiteralPath $envFile)) {
    Write-Host "[警告] 仓库根没有 .env：程序会按默认配置运行，而且无法登录。请先复制模板：Copy-Item .\deploy\windows\.env.example .\.env "
} else {
    $adminLine = Get-Content -LiteralPath $envFile -Encoding UTF8 -ErrorAction SilentlyContinue |
        Where-Object { $_ -match '^\s*CSU_DK_ADMIN_PASSWORD\s*=' } | Select-Object -First 1
    $adminValue = ''
    if ($adminLine) { $adminValue = (($adminLine -split '=', 2)[1]).Trim() }
    if (-not $adminValue) {
        Write-Host "[警告] .env 里的 CSU_DK_ADMIN_PASSWORD 为空：网页与 API 都无法登录。 "
    } elseif ($adminValue -like '请改成强口令*') {
        Write-Host "[警告] .env 里的 CSU_DK_ADMIN_PASSWORD 还是模板占位值，请改成一个强口令。 "
    }
}

# ---- 4. 任务名与是否已存在 ----
if ($TaskName -notmatch '^[^\\/:*?"<>|]{1,120}$') {
    Fail ("任务名不合法：{0} ；不能包含 \ / : * ? 双引号 小于号 大于号 竖线。 " -f $TaskName)
}
$existingTask = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
if ($existingTask) {
    Write-Host ("[提示] 已存在同名任务 {0}（状态：{1}），本次会用 -Force 覆盖注册。 " -f $TaskName, $existingTask.State)
}

# ---- 5. 端口占用提示（不阻断）----
$portOwner = $null
try {
    $portOwner = Get-NetTCPConnection -LocalPort 8443 -State Listen -ErrorAction SilentlyContinue
} catch {
    $portOwner = $null
}
if ($portOwner) {
    $ownerPid = ($portOwner | Select-Object -First 1).OwningProcess
    Write-Host ("[提示] 端口 8443 已被进程占用（PID：{0}）；若是手动测试实例，请先结束它。 " -f $ownerPid)
}

# ---- 6. 日志目录 ----
$logDir = Join-Path $RepoRoot 'logs'
$logFile = Join-Path $logDir 'service.log'
if (-not $DryRun) {
    try {
        New-Item -ItemType Directory -Force -Path $logDir -ErrorAction Stop | Out-Null
    } catch {
        Fail ("无法创建日志目录：{0} ；{1} " -f $logDir, $_.Exception.Message)
    }
}

# ---- 7. 组装开机任务（任务计划程序 2.0 新语法）----
# 触发器：开机启动，延迟 30 秒（给网络和磁盘留出就绪时间）。
$trigger = New-ScheduledTaskTrigger -AtStartup
$trigger.Delay = 'PT30S'

# 动作：cmd.exe /c run-service.cmd（脚本自己把输出追加到 logs\service.log）。
$action = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument ('/c "' + $runService + '"') -WorkingDirectory $RepoRoot

# 账户：SYSTEM + 最高权限，不登录也能运行。 
$taskPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest

# 设置：失败每 1 分钟重启、最多 999 次；不限运行时长；电池/错过启动也照常运行。
$settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -RestartCount 999 `
    -RestartInterval (New-TimeSpan -Minutes 1)

$task = New-ScheduledTask -Action $action -Trigger $trigger -Principal $taskPrincipal -Settings $settings `
    -Description "csu-dk 本机自动打卡服务：开机启动、SYSTEM 账户运行 "

if ($DryRun) {
    Write-Host ""
    Write-Host "[dry-run] 将注册以下任务（未实际创建）： "
    Write-Host ("  任务名     : {0} " -f $TaskName)
    Write-Host ("  执行       : {0} /c ""{1}""" -f $action.Execute, $runService)
    Write-Host ("  工作目录   : {0} " -f $RepoRoot)
    Write-Host  "  触发器     : 开机启动，延迟 30 秒 "
    Write-Host  "  账户       : SYSTEM（最高权限） "
    Write-Host  "  失败重启   : 每 1 分钟，最多 999 次；不限运行时长 "
    Write-Host ("  日志       : {0} " -f $logFile)
    Write-Host ""
    Write-Host "[dry-run] 检查通过，未创建、未启动任何任务。去掉 -DryRun 并以管理员身份运行即可注册。 "
    exit 0
}

# ---- 8. 注册并启动任务 ----
try {
    Register-ScheduledTask -TaskName $TaskName -InputObject $task -Force -ErrorAction Stop | Out-Null
} catch {
    Fail ("注册任务失败：{0} " -f $_.Exception.Message)
}
Write-Host ("任务已注册：{0} " -f $TaskName)

try {
    Start-ScheduledTask -TaskName $TaskName -ErrorAction Stop
} catch {
    Fail ("启动任务失败：{0} " -f $_.Exception.Message)
}

# run-service.cmd 会先 cd 到仓库根再启动 python，给它几秒完成启动。
Start-Sleep -Seconds 5
$taskState = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
$taskInfo = Get-ScheduledTaskInfo -TaskName $TaskName -ErrorAction SilentlyContinue
$logTail = @()
if (Test-Path -LiteralPath $logFile) {
    $logTail = Get-Content -LiteralPath $logFile -Tail 15 -ErrorAction SilentlyContinue
}
if (-not $taskState -or $taskState.State -ne 'Running') {
    $stateText = if ($taskState) { [string]$taskState.State } else { '未查询到 ' }
    Write-Err ("任务已注册，但没有进入 Running 状态（当前：{0}）。日志尾部： " -f $stateText)
    foreach ($line in $logTail) { [Console]::Error.WriteLine($line) }
    [Console]::Error.WriteLine(("排查：看日志、.env 配置与 8443 端口占用；撤销任务：Unregister-ScheduledTask -TaskName '{0}' -Confirm:$false " -f $TaskName))
    exit 1
}

Write-Host ""
Write-Host "==== 安装完成，任务正在运行 ==== "
if ($taskInfo) {
    Write-Host ("  上次运行时间：{0} " -f $taskInfo.LastRunTime)
    Write-Host ("  上次结果代码：{0}（267009 表示任务正在运行） " -f $taskInfo.LastTaskResult)
}
Write-Host ""
Write-Host "验证： "
Write-Host ("  Get-ScheduledTask -TaskName {0} | Select-Object TaskName, State " -f $TaskName)
Write-Host ("  Get-ScheduledTaskInfo -TaskName {0} | Select-Object LastRunTime, LastTaskResult " -f $TaskName)
Write-Host "  Invoke-RestMethod http://127.0.0.1:8443/api/health | ConvertTo-Json -Depth 4 "
Write-Host ("  Get-Content '{0}' -Tail 20 -Wait " -f $logFile)
Write-Host "  浏览器打开 http://127.0.0.1:8443/ ，用 .env 里的 CSU_DK_ADMIN_PASSWORD 登录 "
Write-Host ""
Write-Host "注意：任务以 SYSTEM 运行。如果学校访问依赖某个用户登录后才有的网络（VPN/代理）， "
Write-Host "      请改用 NSSM 并把服务登录账户改成该用户，详见 deploy\windows\README.md 常见问题。 "
Write-Host ""
Write-Host "停止 / 撤销： "
Write-Host ("  Stop-ScheduledTask -TaskName {0} " -f $TaskName)
Write-Host ("  Unregister-ScheduledTask -TaskName {0} -Confirm:`$false " -f $TaskName)
Write-Host ""
exit 0
