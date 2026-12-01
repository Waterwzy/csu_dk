# csu-dk Windows 单机部署手册

本目录提供把 csu-dk 部署到**一台 Windows 机器**上的启动脚本、开机自启脚本和备份脚本。
运行形态：程序就以本机用户/服务身份跑在这台机器上，HTTP 只监听 `127.0.0.1:8443`，
不开放公网、没有邮件服务、没有校园网代理（本机直连学校系统），由 APScheduler
每天在 `CSU_DK_CHECKIN_START`（默认 18:00）后自动打卡。

> 编码约定：本目录下所有文件都是 **UTF-8 无 BOM**；`.ps1` / `.cmd` 还必须是 **CRLF 换行**
> （Windows 服务/任务计划按此执行，git 在 Windows 上默认会保留 CRLF，不要手工改成 LF）。
> `.ps1` 内置了编码兼容引导：在中文 Windows PowerShell 5.1 下会自动按 UTF-8 重新读取自身，
> 中文提示不会乱码。

## 文件清单

| 文件 | 作用 |
| --- | --- |
| `deploy/windows/.env.example` | 单机版环境变量模板，复制到仓库根目录改名为 `.env` |
| `deploy/windows/run-service.cmd` | 前台/任务计划启动入口：切到仓库根，用 `.venv` 的 python 跑 `-m app`，输出追加到 `logs\service.log` |
| `deploy/windows/install-service.ps1` | **首选**开机自启方案：用 NSSM 注册 Windows 服务，开机自启、崩溃自动重启、日志轮转 |
| `deploy/windows/install-task.ps1` | **备选**方案：用任务计划程序创建开机任务（SYSTEM 账户、延迟 30 秒、失败自动重启） |
| `deploy/windows/backup.ps1` | 每日备份：SQLite 在线备份 `csu_dk.db` + `master.key` + 楼栋缓存；支持 `-Restore` 恢复 |
| `deploy/windows/README.md` | 本手册 |

## 目录

1. [前置条件](#1-前置条件)
2. [首次部署](#2-首次部署)
3. [开机自启](#3-开机自启)
4. [电源/睡眠/唤醒设置](#4-电源睡眠唤醒设置)
5. [每日备份与恢复](#5-每日备份与恢复)
6. [日常运维速查](#6-日常运维速查)
7. [常见问题](#7-常见问题)
8. [卸载与迁移](#8-卸载与迁移)

## 0. 命令约定

本手册的命令都在**仓库根目录**执行。每新开一个 PowerShell 窗口，先执行一次：

```powershell
# 改成你的仓库实际路径；后面所有命令都用 $RepoRoot，不写死用户目录
$RepoRoot = 'D:\csu_dk'
Set-Location $RepoRoot
```

说明：

- 本目录的 `.ps1` 脚本统一用 `powershell -NoProfile -ExecutionPolicy Bypass -File ...` 方式执行，
  不依赖系统执行策略设置；如果直接 `.\xxx.ps1` 报"禁止运行脚本"，请改用这种写法。
- 标有"管理员"的步骤需要**以管理员身份运行 Windows PowerShell**（右键开始菜单 → 终端(管理员)）。

## 1. 前置条件

- **系统**：Windows 10 / 11（64 位），建议 Windows 11 或 Windows 10 22H2 以上。
- **权限**：安装服务/任务计划、设置电源策略时需要管理员；首次 `uv sync` 和前台验证普通用户即可。
- **uv** 已安装（`uv --version` 能输出版本号）。未安装时在 PowerShell 执行：
  ```powershell
  powershell -ExecutionPolicy Bypass -c "irm https://astral.sh/uv/install.ps1 | iex"
  ```
  安装后重开一个 PowerShell 窗口。
- **Python**：不需要单独安装，`uv sync` 会按仓库的 `.python-version` / `pyproject.toml` 自动准备 Python 3.14。
- **网络**：本机能正常访问中南大学统一身份认证与智慧学工（先在浏览器手动登录一次确认，
  不需要配置校园网代理）。`uv sync` 首次执行需要能访问 PyPI（可用已配好的镜像）。
- **磁盘**：仓库 + `.venv` + 日志约占 1～2 GB；`D:\Backups\csu-dk` 按每天一份、保留 14 份估算。
- **运行时段**：打卡时段（默认 18:00 起）机器必须开着或处于可被唤醒的睡眠状态，见第 4 节。

## 2. 首次部署

### 2.1 安装依赖

```powershell
Set-Location $RepoRoot
uv sync
uv run python -m app --help      # 能打印用法说明，说明依赖已就绪
```

`uv sync` 会创建/更新仓库下的 `.venv`。

### 2.2 创建 .env 并设置管理员口令

```powershell
Copy-Item -LiteralPath (Join-Path $RepoRoot 'deploy\windows\.env.example') -Destination (Join-Path $RepoRoot '.env')
```

下面的命令用**隐藏输入**设置口令，并以 UTF-8 无 BOM 写回 `.env`：

```powershell
$secure = Read-Host -AsSecureString '输入要设置的管理员口令'
$pw = [System.Net.NetworkCredential]::new('', $secure).Password
$envPath = Join-Path $RepoRoot '.env'
$text = [System.IO.File]::ReadAllText($envPath, [System.Text.Encoding]::UTF8)
$text = $text -replace '(?m)^CSU_DK_ADMIN_PASSWORD=.*$', ('CSU_DK_ADMIN_PASSWORD=' + $pw)
[System.IO.File]::WriteAllText($envPath, $text, (New-Object System.Text.UTF8Encoding($false)))
```

检查关键配置（口令行确认已不是模板占位值）：

```powershell
Select-String -LiteralPath (Join-Path $RepoRoot '.env') -Pattern '^CSU_DK_(HOST|PORT|TZ|DATA_DIR|COOKIE_SECURE)=|^CSU_DK_ADMIN_PASSWORD=.+$' |
    ForEach-Object { $_.Line }
```

注意：

- 数据目录默认是 `<仓库根>\data`；模板里写的是 `CSU_DK_DATA_DIR=D:/csu_dk/data`，
  **如果仓库不在 `D:\csu_dk`，请改这一行**为实际路径或注释掉。
- `.env` 必须是 **UTF-8 无 BOM**：Win10 旧版记事本"另存为 UTF-8"会带 BOM，建议用上面的命令或 VS Code。
- 不要用记事本以外的编辑器把 `.env` 存成 GBK/ANSI（中文口令/注释会乱码）。

### 2.3 前台启动验证

```powershell
Set-Location $RepoRoot
uv run python -m app
```

看到启动横幅和 `http://127.0.0.1:8443/` 即启动成功。首次启动会自动创建数据目录、
`csu_dk.db` 和加密主密钥 `master.key`。也可以不经过 uv 直接前台运行：

```powershell
# 方式一：使用启动脚本（输出追加到 logs\service.log）
.\deploy\windows\run-service.cmd

# 方式二：直接用虚拟环境解释器
.\.venv\Scripts\python.exe -m app
```

另开一个 PowerShell 验证健康检查与页面：

```powershell
Invoke-RestMethod http://127.0.0.1:8443/api/health | ConvertTo-Json -Depth 4
Start-Process 'http://127.0.0.1:8443/'      # 用默认浏览器打开 dashboard
```

`/api/health` 预期返回 `ok: true`、`checkinStart: "18:00"`、
`outboundExits: { healthy: 1, total: 1 }`（单机直连学校，1 表示直连出口可用）。

### 2.4 登录并添加账号

1. 浏览器打开 <http://127.0.0.1:8443/>，输入 `.env` 里的 `CSU_DK_ADMIN_PASSWORD` 登录。
2. 在"添加打卡账号"卡片填入学号与密码，点"添加"，系统会调用 CAS 验证并读取学校打卡时段
   （需要能直连学校系统；验证失败会在表单下方给出原因）。
3. 验证通过后点该账号的"立即打卡"做一次真实打卡，确认链路可用
   （当天已打卡时"今日结果"列会显示已打卡/无需打卡，属正常）。
4. 添加完所有账号后回 dashboard 检查账号状态、今日结果与"最近失败记录"。

### 2.5 停止前台进程

前台窗口按 `Ctrl+C`。确认端口已释放：

```powershell
Get-NetTCPConnection -LocalPort 8443 -State Listen -ErrorAction SilentlyContinue |
    Select-Object LocalAddress, LocalPort, OwningProcess
```

没有输出即可继续安装开机自启。

## 3. 开机自启

### 方案 A（首选）：NSSM 注册为 Windows 服务

**第一步：准备 nssm.exe**

从 <https://nssm.cc/download> 下载 NSSM，解压后把 `win64\nssm.exe` 放到固定位置，
例如 `C:\tools\nssm\nssm.exe`（路径不要带中文和空格更省事）。

**第二步：安装服务**（管理员 PowerShell）

```powershell
Set-Location $RepoRoot
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install-service.ps1 -NssmPath 'C:\tools\nssm\nssm.exe'
```

先只检查、不修改系统（不需要管理员）：

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install-service.ps1 -NssmPath 'C:\tools\nssm\nssm.exe' -DryRun
```

脚本会：检查管理员权限/仓库根/`.venv`/nssm → `nssm install` 注册服务 →
设置 `AppParameters=-u -m app`、`AppDirectory=<仓库根>`、`AppEnvironmentExtra=PYTHONUTF8=1`、
stdout/stderr 写到 `logs\service.log` 并开启 10 MB 轮转、`Start=SERVICE_AUTO_START`、
异常退出自动重启（5 秒延迟）→ 启动服务并检查状态。
服务名默认 `csu-dk`，可用 `-ServiceName` 修改；解释器可用 `-PythonExe` 指定。

**第三步：验证**

```powershell
Get-Service -Name csu-dk | Select-Object Name, Status, StartType
Invoke-RestMethod http://127.0.0.1:8443/api/health | ConvertTo-Json -Depth 4
Get-Content (Join-Path $RepoRoot 'logs\service.log') -Tail 20 -Wait
```

`Status=Running`、`StartType=Automatic` 即正确。重启机器后再看一次 `Get-Service csu-dk` 应为 Running。

**常用运维命令**

```powershell
nssm restart csu-dk              # 重启（改完 .env 后需要）
nssm stop csu-dk                 # 停止
nssm start csu-dk                # 启动
nssm get csu-dk AppParameters    # 查看服务参数
nssm stop csu-dk; nssm remove csu-dk confirm   # 卸载服务
```

### 方案 B（备选）：任务计划程序开机任务

不想安装 NSSM 时使用（管理员 PowerShell）：

```powershell
Set-Location $RepoRoot
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install-task.ps1
# 只检查、不创建任务（不需要管理员）：
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\install-task.ps1 -DryRun
```

脚本会创建任务 `csu-dk`（可用 `-TaskName` 改名）：**SYSTEM 账户、最高权限、开机后延迟 30 秒启动、
启动失败每 1 分钟自动重启（最多 999 次）、不限运行时长**，执行 `deploy\windows\run-service.cmd`，
日志同样写 `logs\service.log`。脚本最后会立即启动任务并检查状态。

验证与撤销：

```powershell
Get-ScheduledTask -TaskName csu-dk | Select-Object TaskName, State
Get-ScheduledTaskInfo -TaskName csu-dk | Select-Object LastRunTime, LastTaskResult, NumberOfMissedRuns
Stop-ScheduledTask -TaskName csu-dk
Unregister-ScheduledTask -TaskName csu-dk -Confirm:$false
```

**两种方案怎么选**：优先 NSSM——崩溃自动拉起、日志轮转、可用 `Get-Service`/服务管理器统一管理；
不想装第三方程序、或只用得到"开机跑起来"时用任务计划程序。
两种方案不要同时启用（会抢 8443 端口）。

### 3.1 切换/重装注意事项

- 换方案前先卸载旧的自启（NSSM 服务或计划任务），并确认 8443 端口没有残留进程。
- 修改 `.env`、升级代码、重装依赖后都要**重启服务**。
- 服务以 `LocalSystem`（SYSTEM）运行；如果学校访问依赖用户级 VPN/代理，见 [7.4](#74-system-账户没有网络--依赖用户级-vpn-或代理)。

## 4. 电源/睡眠/唤醒设置

自动打卡依赖机器在 18:00 时段是醒着的。下面的命令按机器形态选择执行（管理员 PowerShell）。

### 4.1 台式机/固定电源：禁止睡眠

```powershell
powercfg /change standby-timeout-ac 0     # 接通电源不进入睡眠
powercfg /change hibernate-timeout-ac 0   # 不自动休眠
powercfg /change disk-timeout-ac 0        # 硬盘不休眠
powercfg /change monitor-timeout-ac 10    # 显示器 10 分钟关闭（省电，不影响程序）
```

### 4.2 笔记本：合盖不动作 + 允许唤醒定时器

```powershell
# 合盖动作：0=不采取任何操作 1=睡眠 2=休眠 3=关机；这里接通电源设为 0
powercfg /setacvalueindex SCHEME_CURRENT 4f971e89-eebd-4455-a8de-9e59040e7347 5ca83367-6e45-459f-a27b-476b1d01c936 0
# 允许唤醒定时器（接通电源）
powercfg /setacvalueindex SCHEME_CURRENT 238c9fa8-0aad-41ed-83f4-97be242c8f20 bd3b718a-0680-4d9d-8ab2-e1d2b4ac806d 1
powercfg /setactive SCHEME_CURRENT
```

查看当前设置：

```powershell
powercfg /query SCHEME_CURRENT SUB_BUTTONS     # 合盖动作
powercfg /waketimers                           # 已设置的唤醒定时器
```

### 4.3 每天 17:55 唤醒任务（推荐）

在**管理员** PowerShell 执行：

```powershell
$wakeAction = New-ScheduledTaskAction -Execute 'cmd.exe' -Argument '/c exit'
$wakeTrigger = New-ScheduledTaskTrigger -Daily -At '17:55'
$wakeSettings = New-ScheduledTaskSettingsSet -WakeToRun -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries
Register-ScheduledTask -TaskName 'csu-dk-wake' -Action $wakeAction -Trigger $wakeTrigger -Settings $wakeSettings -Description '17:55 唤醒机器，保证 18:00 自动打卡' -Force
```

验证：

```powershell
Get-ScheduledTask -TaskName csu-dk-wake | Select-Object TaskName, State
powercfg /waketimers     # 应能看到 17:55 的唤醒定时器
powercfg /lastwake       # 查看最近一次唤醒来源
```

限制与建议：

- 唤醒定时器只能把**睡眠**中的机器叫醒；休眠/关机能否自动开机取决于 BIOS 的 RTC 唤醒设置。
- 台式机建议用"睡眠"而不是"关机"；若必须关机，请在 BIOS 里开启 RTC/定时开机并在第 4.3 节基础上
  用主板厂商工具或 BIOS 自带排程。
- 笔记本合盖后如果系统强制睡眠，确认 4.2 已把"合盖动作"改为 0，且接通电源。

### 4.4 时区与时间同步

```powershell
Get-TimeZone                                   # 应为 (UTC+08:00) 北京/上海
Set-TimeZone -Id 'China Standard Time'         # 时区不对时修正（管理员）
w32tm /resync                                  # 手动校时（管理员）
```

程序按 `.env` 的 `CSU_DK_TZ=Asia/Shanghai` 计算打卡时段，系统时间/时区错误会直接导致错过时段。

## 5. 每日备份与恢复

备份内容：`data\csu_dk.db`（SQLite 在线备份 + integrity_check）、`data\master.key`、
`data\buildings.learned.json`（存在才备份）。**`csu_dk.db` 与 `master.key` 必须成对保管**：
丢失 `master.key` 后，数据库里加密保存的学号密码将无法解密，只能重新录入账号。

### 5.1 手动备份

```powershell
Set-Location $RepoRoot
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\backup.ps1
```

产物：`D:\Backups\csu-dk\yyyyMMdd-HHmmss\`，含 `csu_dk.db`、`master.key`、
`buildings.learned.json`、`manifest.txt`（记录来源与 SHA256）。

可用参数：

```powershell
# 备份根目录、保留天数/份数、数据目录（.env 改过 CSU_DK_DATA_DIR 时必须传 -DataDir）
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\backup.ps1 -BackupRoot 'E:\Backups\csu-dk' -KeepDays 30 -DataDir 'D:\csu_dk\data'
```

默认删除超过 14 天的备份，且最多保留最近 14 份。备份失败时脚本以非 0 退出并把错误写到 stderr。
备份可以在服务运行时执行（SQLite 在线备份）。

### 5.2 注册每日自动备份（建议 12:30）

管理员 PowerShell 执行（同样的命令也写在 `backup.ps1` 头部注释的 `.NOTES` 里，可用
`Get-Help .\deploy\windows\backup.ps1 -Full` 查看）：

```powershell
Set-Location $RepoRoot
$backupScript = Join-Path $RepoRoot 'deploy\windows\backup.ps1'
$backupAction = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument ('-NoProfile -ExecutionPolicy Bypass -File "{0}"' -f $backupScript)
$backupTrigger = New-ScheduledTaskTrigger -Daily -At '12:30'
$backupPrincipal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest
Register-ScheduledTask -TaskName 'csu-dk-backup' -Action $backupAction -Trigger $backupTrigger -Principal $backupPrincipal -Description 'csu-dk 每日数据备份' -Force
Start-ScheduledTask -TaskName 'csu-dk-backup'
```

验证：

```powershell
Get-ScheduledTask -TaskName csu-dk-backup | Select-Object TaskName, State
Get-ScheduledTaskInfo -TaskName 'csu-dk-backup' | Select-Object LastRunTime, LastTaskResult
Get-ChildItem 'D:\Backups\csu-dk' | Sort-Object Name -Descending | Select-Object -First 5 Name, LastWriteTime
```

撤销：

```powershell
Unregister-ScheduledTask -TaskName 'csu-dk-backup' -Confirm:$false
```

备份目录含敏感数据（加密后的账号密码、学号、坐标、打卡记录），建议：
放在 BitLocker 加密盘、限制 NTFS 权限、并定期把整份备份拷贝到另一台机器/移动硬盘做离线副本。

### 5.3 恢复演练（建议每季度一次）

**第 1 步：停止服务**（必须先停，否则数据库可能被覆盖到一半）

```powershell
nssm stop csu-dk                                # NSSM 方案
# 或：Stop-ScheduledTask -TaskName csu-dk       # 任务计划方案
Get-Service -Name csu-dk -ErrorAction SilentlyContinue | Select-Object Name, Status
Get-NetTCPConnection -LocalPort 8443 -State Listen -ErrorAction SilentlyContinue
```

以上查询应显示服务已停止、8443 无监听。若是手动前台实例，先在对应窗口 `Ctrl+C`。

**第 2 步：执行恢复**

```powershell
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\backup.ps1 -Restore 'D:\Backups\csu-dk\20261201-123000'
```

脚本会：校验备份完整性（master.key 必须是 32 字节）→ 再次确认服务/端口已停 →
把当前 data 另存为 `D:\Backups\csu-dk\pre-restore-yyyyMMdd-HHmmss\`
→ 还原 `csu_dk.db`/`master.key`/`buildings.learned.json`。

**第 3 步：启动并验证**

```powershell
nssm start csu-dk
Invoke-RestMethod http://127.0.0.1:8443/api/health | ConvertTo-Json -Depth 4
```

浏览器登录，确认账号列表、打卡记录都回来了（账号密码能正常解密即说明 master.key 配对正确）。
如果恢复到错误备份：用 `pre-restore-*` 目录再执行一次 `-Restore` 回滚。

## 6. 日常运维速查

```powershell
# 日志（实时跟随）
Get-Content (Join-Path $RepoRoot 'logs\service.log') -Tail 50 -Wait

# 健康检查
Invoke-RestMethod http://127.0.0.1:8443/api/health | ConvertTo-Json -Depth 4

# 服务状态 / 重启
Get-Service csu-dk
nssm restart csu-dk

# 升级代码后的标准流程：备份 → 停服务 → uv sync → 起服务
powershell -NoProfile -ExecutionPolicy Bypass -File .\deploy\windows\backup.ps1
nssm stop csu-dk
uv sync
nssm start csu-dk
```

- 改 `.env` 后必须重启服务。
- `logs\service.log` 由 NSSM 按 10 MB 轮转；任务计划方案下日志不会自动轮转，
  服务停止时可手动清空该文件。
- 不要在服务运行时直接删除/覆盖 `data` 目录里的文件。

## 7. 常见问题

### 7.1 服务起来了，但 18:00 没自动打卡

按顺序排查：

1. 服务在跑：`Get-Service csu-dk`；端口在听：`Get-NetTCPConnection -LocalPort 8443 -State Listen`。
2. 看日志最近 100 行：`Get-Content .\logs\service.log -Tail 100`，搜 `checkin`、`error`。
3. 健康检查：`Invoke-RestMethod http://127.0.0.1:8443/api/health | ConvertTo-Json -Depth 4`，
   看返回的本地时间、`checkinStart` 和 `outboundExits`（healthy=0 表示本机无法直连学校）。
4. 打开 dashboard 看"最近失败记录"卡片：密码失效、学校 IP 冻结、已打过卡、时段变更等都会显示。
5. 账号是否启用（被停用的账号不会打卡）；账号的"不早于"时间是否被设得太晚；学校打卡时段是否变化。
6. 机器当时是否在睡眠/关机：`powercfg /lastwake`、`powercfg /waketimers`；
   事件查看器 → Windows 日志 → 系统 里查电源事件。
7. 系统时间/时区：`Get-Date`、`Get-TimeZone`。
8. 学校侧：用浏览器手动登录统一身份认证，确认账号密码、网络都正常；若学校冻结了出口 IP，
   程序会在冷却后自动重试。

### 7.2 启动时提示端口 8443 被占用

```powershell
Get-NetTCPConnection -LocalPort 8443 -State Listen | Select-Object LocalAddress, OwningProcess
Get-Process -Id <上面的 OwningProcess> | Select-Object Id, ProcessName, Path
```

多半是之前手动运行的 python 实例没退出（`run-service.cmd` 窗口还在）。结束它：
`Stop-Process -Id <PID>`，再重启服务。

### 7.3 登录后又跳回登录页 / Cookie 不保存

本机明文 HTTP 部署时 `.env` 里 **`CSU_DK_COOKIE_SECURE` 必须是 `false`**。
改成 `true` 会导致浏览器拒绝保存登录 Cookie。修改后重启服务，并清除浏览器对 `127.0.0.1:8443`
的 Cookie 再登录。

### 7.4 SYSTEM 账户没有网络 / 依赖用户级 VPN 或代理

现象：服务以 SYSTEM 运行，日志里出现连接超时/连接被拒，但当前用户用浏览器访问学校系统正常。

原因：Windows 服务的 `LocalSystem` 账户不继承用户会话里的 VPN、代理或校园网客户端登录态。
处理（任选其一）：

1. 把 NSSM 服务改成用某个登录用户运行（需要该用户密码）：
   ```powershell
   nssm set csu-dk ObjectName ".\你的用户名" "你的密码"
   nssm restart csu-dk
   ```
   密码会出现在命令行历史里；更稳妥是用"服务"管理器 → 属性 → "登录"页填写。
   换成普通用户后，要保证该用户对仓库目录和 `data` 目录有读写权限。
2. 任务计划方案：把任务改为"只在用户登录时运行"，并让该用户保持登录（无人值守不推荐）。
3. 让 VPN/校园网客户端支持开机自启并作用于系统级网络连接。
4. 本改造默认直连学校系统：若不需要代理/VPN，先确认 Windows 防火墙没有阻止 `python.exe` 出站。

### 7.5 data 目录权限与安全

Windows 没有 POSIX 权限位（程序会跳过 `chmod`），`data` 里保存的是：
加密后的学号密码、学号、楼栋坐标、打卡记录。建议：

- 打开 BitLocker（系统盘/数据盘）加密；
- 把 `data` 目录 ACL 收紧到 SYSTEM/Administrators 或运行服务用的账户：
  ```powershell
  $DataDir = Join-Path $RepoRoot 'data'
  icacls $DataDir /inheritance:r /grant:r 'SYSTEM:(OI)(CI)F' 'Administrators:(OI)(CI)F'
  ```
- 备份目录同样按敏感数据处理。

### 7.6 服务启动失败 / 反复重启

1. `Get-Content .\logs\service.log -Tail 100` 看完整报错；
2. 常见原因：`.env` 配置错误（程序会拒绝启动并打印"配置有问题"）、缺少/损坏 `master.key`、
   端口被占用、`.venv` 被删、普通用户账户没有目录权限；
3. 前台复现：停止服务后执行 `.\deploy\windows\run-service.cmd`，终端能看到完整错误；
4. 事件查看器 → Windows 日志 → 应用程序 里找 `csu-dk` / `nssm` 记录。

### 7.7 忘记管理员口令

口令只存在于 `.env` 的 `CSU_DK_ADMIN_PASSWORD`，与数据库无关。直接改 `.env`（用第 2.2 节的命令）
然后重启服务即可，不影响数据和备份。

### 7.8 master.key 丢失或损坏

现象：启动报"加密密钥不存在/内容非法"，或账号被标记为需重新提交密码。

`master.key` 丢失后，数据库里用旧密钥加密的账号密码无法恢复，只能重新添加账号。
请从**成对**的备份里恢复 `csu_dk.db` + `master.key`（见 5.3），这也是备份脚本强制一起备份、
恢复时校验密钥格式的原因。

### 7.9 系统时间/时区不对

```powershell
Get-TimeZone
Set-TimeZone -Id 'China Standard Time'    # 管理员
w32tm /resync                             # 管理员
```

程序按 `CSU_DK_TZ=Asia/Shanghai` 计算打卡时段，系统时间偏差大会错过学校开放时段。

### 7.10 NSSM 是什么？可以不用吗？

NSSM（Non-Sucking Service Manager）是免费开源的小工具，把普通 exe 包装成 Windows 服务。
下载：<https://nssm.cc/download>。不想安装第三方软件就用第 3 节方案 B（任务计划程序）。
注意：本仓库的 `install-service.ps1` 本身不依赖 nssm 的 Python 包，只是调用 `nssm.exe`。

## 8. 卸载与迁移

**卸载开机自启**

```powershell
# NSSM 方案
nssm stop csu-dk
nssm remove csu-dk confirm

# 任务计划方案
Stop-ScheduledTask -TaskName csu-dk -ErrorAction SilentlyContinue
Unregister-ScheduledTask -TaskName csu-dk -Confirm:$false
```

辅助任务（如已创建）：

```powershell
Unregister-ScheduledTask -TaskName 'csu-dk-wake' -Confirm:$false
Unregister-ScheduledTask -TaskName 'csu-dk-backup' -Confirm:$false
```

**迁移到新机器**

1. 新机器上准备仓库：`uv sync`；
2. 复制 `.env` 并按新路径改 `CSU_DK_DATA_DIR`、重设口令；
3. 把旧机器最新一份备份里的 `csu_dk.db` + `master.key`（+ `buildings.learned.json`）
   放到新机器的数据目录（或直接用 `backup.ps1 -Restore`）；
4. 按第 3 节安装开机自启，按第 4 节设置电源策略；
5. 登录 dashboard 验证账号与打卡记录，点"立即打卡"做一次真实校验。

## 9. 安全提醒

- 程序只监听 `127.0.0.1`，**不要**把 `CSU_DK_HOST` 改成 `0.0.0.0` 暴露到局域网/公网；
- `.env` 含管理员口令，已被 `.gitignore` 忽略，不要提交、不要发给别人；
- `data\` 与备份目录含敏感数据，按 7.5 处理；
- 管理口令建议 16 位以上随机串，并定期更换（改 `.env` → 重启服务）。
