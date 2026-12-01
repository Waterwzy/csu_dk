#requires -Version 5.1
<#
.SYNOPSIS
  用 NSSM 把 csu-dk 安装为 Windows 服务（开机自启 + 崩溃自动重启）。
.DESCRIPTION
  单机 Windows 部署的首选方案。脚本依次完成： 
    1. 校验管理员权限、仓库根目录、.venv 解释器与 nssm.exe； 
    2. 用 nssm install/set 注册服务：应用参数 -u -m app、工作目录、PYTHONUTF8=1、 
       stdout/stderr 写入 logs\service.log 并开启轮转、SERVICE_AUTO_START、 
       异常退出自动重启（延迟 5 秒）； 
    3. 启动服务并等待检查状态，最后打印验证命令与卸载命令。
  日志位置：<仓库根>\logs\service.log（NSSM 按 10 MB 轮转）。
  需要管理员权限。加 -DryRun 可以只做检查并打印命令，不修改系统（不需要管理员）。
.PARAMETER RepoRoot
  仓库根目录。默认取环境变量 CSU_DK_REPO_ROOT，否则按本脚本位置推导 
  （本脚本位于 <仓库根>\deploy\windows\，上两级即仓库根）。
.PARAMETER NssmPath
  nssm.exe 的完整路径。默认从 PATH 查找；没有 nssm 时先到 https://nssm.cc/download 下载。 
.PARAMETER ServiceName
  Windows 服务名，默认 csu-dk。 
.PARAMETER PythonExe
  Python 解释器路径，默认 <RepoRoot>\.venv\Scripts\python.exe。 
.PARAMETER DryRun
  只检查并打印将要执行的 nssm 命令，不实际安装或启动服务。
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install-service.ps1
.EXAMPLE
  powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install-service.ps1 -NssmPath C:\tools\nssm\nssm.exe -DryRun
#>
param(
    [string]$RepoRoot = $(if ($env:CSU_DK_REPO_ROOT) { $env:CSU_DK_REPO_ROOT } elseif ($PSScriptRoot) { Join-Path $PSScriptRoot '..\..' } else { (Get-Location).Path }),
    [string]$NssmPath = '',
    [string]$ServiceName = 'csu-dk',
    [string]$PythonExe = '',
    [switch]$DryRun
)

# ==== UTF-8 引导（Windows PowerShell 5.1 兼容）====
# 本文件以 UTF-8 无 BOM 保存。Windows PowerShell 5.1 在中文（GBK/936）等非 UTF-8
# 系统代码页下，会把无 BOM 脚本按 ANSI 解码，导致中文提示乱码。检测到这种环境时， 
# 用 UTF-8 重新读取本文件并执行一遍（参数与退出码原样传递）；PowerShell 7+ 不需要。
if (-not $env:CSU_DK_UTF8_REEXEC -and $PSCommandPath -and
    $PSVersionTable.PSVersion.Major -lt 6 -and
    [System.Text.Encoding]::Default.CodePage -ne 65001) {
    $env:CSU_DK_UTF8_REEXEC = '1'
    try {
        $text = [System.Text.Encoding]::UTF8.GetString([System.IO.File]::ReadAllBytes($PSCommandPath))
        $sb = [ScriptBlock]::Create($text)
        $forward = @{ RepoRoot = $RepoRoot; NssmPath = $NssmPath; ServiceName = $ServiceName; PythonExe = $PythonExe }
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

function Invoke-Nssm([string[]]$NssmArgs) {
    $display = "nssm " + ($NssmArgs -join ' ')
    if ($DryRun) {
        Write-Host ("[dry-run] " + $display)
        return
    }
    $output = & $NssmPath @NssmArgs 2>&1
    if ($LASTEXITCODE -ne 0) {
        Fail ("nssm 命令失败（退出码 {0}）：{1} ；输出：{2} " -f $LASTEXITCODE, $display, (($output | Out-String).Trim()))
    }
}

Write-Host ""
Write-Host "==== csu-dk Windows 服务安装（NSSM） ==== "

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

# ---- 2. 仓库根目录 ----
$RepoRoot = [System.IO.Path]::GetFullPath($RepoRoot).TrimEnd('\', '/')
if (-not (Test-Path -LiteralPath (Join-Path $RepoRoot 'app\__main__.py'))) {
    Fail ("找不到仓库根目录（缺少 app\__main__.py）：{0} ；请用 -RepoRoot 指定仓库根。 " -f $RepoRoot)
}
Write-Host ("仓库根：{0} " -f $RepoRoot)

# ---- 3. .env 检查（只警告，不阻断）----
$envFile = Join-Path $RepoRoot '.env'
if (-not (Test-Path -LiteralPath $envFile)) {
    Write-Host "[警告] 仓库根没有 .env：程序会按默认配置运行，而且无法登录。请先复制模板：Copy-Item .\deploy\windows\.env.example .\.env "
} else {
    $envBytes = [System.IO.File]::ReadAllBytes($envFile)
    if ($envBytes.Length -ge 3 -and $envBytes[0] -eq 0xEF -and $envBytes[1] -eq 0xBB -and $envBytes[2] -eq 0xBF) {
        Write-Host "[警告] .env 带 UTF-8 BOM：请改成 UTF-8 无 BOM，否则第一个配置项可能读不到。 "
    }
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

# ---- 4. Python 解释器 ----
if (-not $PythonExe) {
    $PythonExe = Join-Path $RepoRoot '.venv\Scripts\python.exe'
} else {
    $PythonExe = [System.IO.Path]::GetFullPath($PythonExe)
}
if (-not (Test-Path -LiteralPath $PythonExe)) {
    Fail ("找不到 Python 解释器：{0} ；请先在仓库根执行 uv sync。 " -f $PythonExe)
}
Write-Host ("Python 解释器：{0} " -f $PythonExe)

# ---- 5. nssm ----
if (-not $NssmPath) {
    $nssmCommand = Get-Command nssm -ErrorAction SilentlyContinue
    if ($nssmCommand) { $NssmPath = $nssmCommand.Source }
}
if ($NssmPath) {
    $NssmPath = [System.IO.Path]::GetFullPath($NssmPath)
    if (-not (Test-Path -LiteralPath $NssmPath)) {
        Fail ("指定的 nssm.exe 不存在：{0} " -f $NssmPath)
    }
} else {
    if (-not $DryRun) {
        Fail "找不到 nssm.exe：请从 https://nssm.cc/download 下载解压，并用 -NssmPath 指定 nssm.exe 路径（例如 -NssmPath C:\tools\nssm\nssm.exe）。 "
    }
    $NssmPath = 'nssm.exe（未找到，仅打印） '
    Write-Host "[提示] 未找到 nssm.exe：真实执行前必须先下载并用 -NssmPath 指定。 "
}
Write-Host ("nssm：{0}" -f $NssmPath)

# ---- 6. 服务名与是否已存在 ----
if ($ServiceName -notmatch '^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$') {
    Fail ("服务名不合法：{0} ；只允许字母、数字、点、下划线和连字符。 " -f $ServiceName)
}
$existing = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
if ($existing) {
    if ($DryRun) {
        Write-Host ("[提示] 已存在同名服务 {0}（状态：{1}）；真实执行会失败，请先卸载或换名。 " -f $ServiceName, $existing.Status)
    } else {
        Fail ("服务 {0} 已存在（状态：{1}）。如需重装请先执行：nssm stop {0} ; nssm remove {0} confirm " -f $ServiceName, $existing.Status)
    }
}

# ---- 7. 端口占用提示（不阻断）----
$portOwner = $null
try {
    $portOwner = Get-NetTCPConnection -LocalPort 8443 -State Listen -ErrorAction SilentlyContinue
} catch {
    $portOwner = $null
}
if ($portOwner) {
    $ownerPid = ($portOwner | Select-Object -First 1).OwningProcess
    Write-Host ("[提示] 端口 8443 已被进程占用（PID：{0}）；若是手动测试实例，请先结束它再启动服务。 " -f $ownerPid)
}

# ---- 8. 日志目录与 nssm 配置清单 ----
$logDir = Join-Path $RepoRoot 'logs'
$logFile = Join-Path $logDir 'service.log'
if (-not $DryRun) {
    try {
        New-Item -ItemType Directory -Force -Path $logDir -ErrorAction Stop | Out-Null
    } catch {
        Fail ("无法创建日志目录：{0} ；{1} " -f $logDir, $_.Exception.Message)
    }
}

$nssmCommands = @(
    @('install', $ServiceName, $PythonExe),
    @('set', $ServiceName, 'AppParameters', '-u -m app'),
    @('set', $ServiceName, 'AppDirectory', $RepoRoot),
    @('set', $ServiceName, 'AppEnvironmentExtra', 'PYTHONUTF8=1'),
    @('set', $ServiceName, 'AppStdout', $logFile),
    @('set', $ServiceName, 'AppStderr', $logFile),
    @('set', $ServiceName, 'AppRotateFiles', '1'),
    @('set', $ServiceName, 'AppRotateOnline', '1'),
    @('set', $ServiceName, 'AppRotateBytes', '10485760'),
    @('set', $ServiceName, 'Start', 'SERVICE_AUTO_START'),
    @('set', $ServiceName, 'AppExit', 'Default', 'Restart'),
    @('set', $ServiceName, 'AppRestartDelay', '5000')
)

Write-Host "将执行以下 nssm 配置： "
foreach ($step in $nssmCommands) { Invoke-Nssm $step }

# ---- 9. 启动服务 ----
Invoke-Nssm @('start', $ServiceName)
if ($DryRun) {
    Write-Host ""
    Write-Host "[dry-run] 检查通过，未安装、未启动任何服务。去掉 -DryRun 并以管理员身份运行即可安装。 "
    exit 0
}

Start-Sleep -Seconds 3
$service = Get-Service -Name $ServiceName -ErrorAction SilentlyContinue
$logTail = @()
if (Test-Path -LiteralPath $logFile) {
    $logTail = Get-Content -LiteralPath $logFile -Tail 15 -ErrorAction SilentlyContinue
}
if (-not $service -or $service.Status -ne 'Running') {
    $statusText = if ($service) { [string]$service.Status } else { '未查询到 ' }
    Write-Err ("服务已安装，但没有进入 Running 状态（当前：{0}）。日志尾部： " -f $statusText)
    foreach ($line in $logTail) { [Console]::Error.WriteLine($line) }
    [Console]::Error.WriteLine(("排查：看 .env 配置、8443 端口占用；修复后执行 nssm restart {0} " -f $ServiceName))
    exit 1
}

Write-Host ""
Write-Host "==== 安装完成，服务正在运行 ==== "
Write-Host ""
Write-Host "验证： "
Write-Host ("  Get-Service {0} " -f $ServiceName)
Write-Host "  Invoke-RestMethod http://127.0.0.1:8443/api/health | ConvertTo-Json -Depth 4 "
Write-Host ("  Get-Content '{0}' -Tail 20 -Wait " -f $logFile)
Write-Host "  浏览器打开 http://127.0.0.1:8443/ ，用 .env 里的 CSU_DK_ADMIN_PASSWORD 登录 "
Write-Host ""
Write-Host "重启 / 停止 / 卸载： "
Write-Host ("  nssm restart {0} " -f $ServiceName)
Write-Host ("  nssm stop {0} " -f $ServiceName)
Write-Host ("  nssm stop {0} ; nssm remove {0} confirm " -f $ServiceName)
Write-Host ""
exit 0
