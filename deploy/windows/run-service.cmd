@echo off
chcp 65001 >nul 2>&1
setlocal EnableExtensions

rem ============================================================================
rem csu-dk 单机版启动入口（Windows）：前台运行，或由任务计划程序开机调用。
rem ----------------------------------------------------------------------------
rem 用法：
rem   deploy\windows\run-service.cmd                按本脚本位置推导仓库根
rem   deploy\windows\run-service.cmd D:\some\repo   显式指定仓库根（建议加引号）
rem   set CSU_DK_REPO_ROOT=D:\some\repo ^& deploy\windows\run-service.cmd
rem
rem 说明：
rem   - 仓库根解析优先级：命令行参数 > 环境变量 CSU_DK_REPO_ROOT > 本脚本位置的上两级；
rem   - 工作目录切到仓库根，PYTHONUTF8=1，标准输出/错误全部追加到 logs\service.log；
rem   - 使用仓库虚拟环境的 .venv\Scripts\python.exe -u -m app；
rem   - NSSM 安装的服务由 install-service.ps1 直接调用 python，不经过本脚本；
rem   - 本文件必须保存为 UTF-8 无 BOM + CRLF 换行（chcp 65001 保证中文正常显示）。
rem ============================================================================

rem ---- 解析仓库根 ----
if not "%~1"=="" goto :repo_arg
if defined CSU_DK_REPO_ROOT goto :repo_env
set "REPO_ROOT=%~dp0..\.."
goto :repo_check

:repo_arg
set "REPO_ROOT=%~1"
goto :repo_check

:repo_env
set "REPO_ROOT=%CSU_DK_REPO_ROOT%"
goto :repo_check

:repo_check
for %%I in ("%REPO_ROOT%") do set "REPO_ROOT=%%~fI"
if not exist "%REPO_ROOT%\app\__main__.py" goto :err_repo
if not exist "%REPO_ROOT%\.venv\Scripts\python.exe" goto :err_python

rem ---- 日志目录 ----
set "LOG_DIR=%REPO_ROOT%\logs"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%" >nul 2>&1
if not exist "%LOG_DIR%" goto :err_log
set "LOG_FILE=%LOG_DIR%\service.log"

rem ---- 运行环境 ----
rem PYTHONUTF8=1 让 python 的标准输出/错误固定使用 UTF-8，日志里的中文不乱码
set "PYTHONUTF8=1"
set "PYTHONIOENCODING=utf-8"
cd /d "%REPO_ROOT%"
echo csu-dk 启动中，日志写入：%LOG_FILE%

rem ---- 启动服务（输出与错误追加到同一个日志文件）----
>>"%LOG_FILE%" echo [%date% %time%] ===== 启动 csu-dk =====
"%REPO_ROOT%\.venv\Scripts\python.exe" -u -m app >>"%LOG_FILE%" 2>&1
set "RC=%ERRORLEVEL%"
>>"%LOG_FILE%" echo [%date% %time%] ===== csu-dk 退出，返回码 %RC% =====
exit /b %RC%

:err_repo
1>&2 echo [错误] 找不到仓库根：%REPO_ROOT% 缺少 app\__main__.py
1>&2 echo        用法：run-service.cmd [仓库根目录]  或  设置环境变量 CSU_DK_REPO_ROOT
exit /b 2

:err_python
1>&2 echo [错误] 找不到 python 解释器：%REPO_ROOT%\.venv\Scripts\python.exe
1>&2 echo        请先在仓库根执行：uv sync
exit /b 2

:err_log
1>&2 echo [错误] 无法创建日志目录：%LOG_DIR%
exit /b 2
