@echo off
chcp 65001 >nul
setlocal EnableExtensions
title Universal Agent

rem ============================================================
rem  Universal Agent 快捷启动脚本（Windows）
rem  用法：start.bat [模式] [参数...]
rem  不带参数双击 = 启动桌面端（后端常驻 + 应用窗口）
rem  详细模式见 start.bat help
rem ============================================================

cd /d "%~dp0"
set "ROOT=%CD%"

rem ---- 优先使用仓库自带虚拟环境 ----
set "PY=%ROOT%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
set "PYW=%ROOT%\.venv\Scripts\pythonw.exe"
set "PYTHONPATH=%ROOT%\src;%ROOT%"

rem ---- 解析参数：第一个是模式，其余原样透传 ----
set "MODE=%~1"
set "REST=%2 %3 %4 %5 %6 %7 %8 %9"
if "%MODE%"=="" set "MODE=desktop"

if /i "%MODE%"=="help" goto :help
if /i "%MODE%"=="-h" goto :help
if /i "%MODE%"=="--help" goto :help
if /i "%MODE%"=="desktop" goto :desktop
if /i "%MODE%"=="web" goto :web
if /i "%MODE%"=="api" goto :api
if /i "%MODE%"=="chat" goto :personal
if /i "%MODE%"=="personal" goto :personal
if /i "%MODE%"=="local" goto :local
if /i "%MODE%"=="headless" goto :headless
if /i "%MODE%"=="build" goto :build
if /i "%MODE%"=="stop" goto :stop
if /i "%MODE%"=="status" goto :status
if /i "%MODE%"=="pet" goto :pet

echo [错误] 未知模式: %MODE%
echo.
goto :help_err

rem ------------------------------------------------------------
:desktop
rem 默认：桌面端窗口。窗口加载 frontend\dist，缺失时自动构建。
if not exist "%ROOT%\frontend\dist\index.html" (
    echo [提示] 未找到 frontend\dist，正在构建前端...
    where npm >nul 2>nul
    if errorlevel 1 (
        echo [错误] 未找到 npm，无法构建前端。请先安装 Node.js 并在 frontend 目录执行 npm install。
        pause
        exit /b 1
    )
    call npm --prefix "%ROOT%\frontend" run build
    if not exist "%ROOT%\frontend\dist\index.html" (
        echo [错误] 前端构建失败，无法打开界面。
        pause
        exit /b 1
    )
)
echo [启动] 桌面端 Universal Agent ...
if not "%~2"=="" goto :desktop_console
rem 无额外参数：后台拉起，不残留控制台窗口；排障请用 start.bat desktop --debug
if exist "%PYW%" (
    start "" "%PYW%" -m universal_agent.interfaces.desktop.desktop --no-companion
) else (
    start "" "%PY%" -m universal_agent.interfaces.desktop.desktop --no-companion
)
echo [完成] 已拉起桌面端。停止后端：start.bat stop
exit /b 0

:desktop_console
"%PY%" -m universal_agent.interfaces.desktop.desktop %REST%
exit /b %errorlevel%

rem ------------------------------------------------------------
:web
rem 开发联调：后端 :8000 + Vite :5173（前端热更新，走代理）
where npm >nul 2>nul
if errorlevel 1 (
    echo [错误] 未找到 npm，请先安装 Node.js。
    pause
    exit /b 1
)
echo [启动] 后端 http://127.0.0.1:8000
start "UA-Backend :8000" /D "%ROOT%" cmd /k ""%PY%" -m universal_agent.interfaces.api.server --port 8000"
timeout /t 2 /nobreak >nul
echo [启动] 前端开发服务器 http://localhost:5173
start "UA-Frontend :5173" /D "%ROOT%\frontend" cmd /k "npm run dev"
echo [完成] 已在新窗口启动后端与前端。浏览器打开 http://localhost:5173
exit /b 0

rem ------------------------------------------------------------
:api
rem 独立后端 HTTP 服务，默认端口 8000；可追加参数覆盖，例如 start.bat api --port 9000
if "%~2"=="" set "REST=--port 8000"
echo [启动] 后端 API http://127.0.0.1:8000
"%PY%" -m universal_agent.interfaces.api.server %REST%
exit /b %errorlevel%

rem ------------------------------------------------------------
:personal
rem 个人助理（交互式对话，profiles\personal.yaml）
"%PY%" "%ROOT%\applications\personal\main.py" %REST%
exit /b %errorlevel%

rem ------------------------------------------------------------
:local
rem 本机开发（只跑本机工具，profiles\local.yaml）
"%PY%" "%ROOT%\applications\local\main.py" %REST%
exit /b %errorlevel%

rem ------------------------------------------------------------
:headless
rem 无头一次性任务（profiles\headless.yaml，默认只读）
if "%~2"=="" (
    echo [用法] start.bat headless "把 docs 下的 markdown 汇总成一份摘要"
    pause
    exit /b 2
)
"%PY%" "%ROOT%\applications\headless\main.py" %REST%
exit /b %errorlevel%

rem ------------------------------------------------------------
:build
rem 构建前端到 frontend\dist
where npm >nul 2>nul
if errorlevel 1 (
    echo [错误] 未找到 npm，请先安装 Node.js。
    pause
    exit /b 1
)
call npm --prefix "%ROOT%\frontend" run build
exit /b %errorlevel%

rem ------------------------------------------------------------
:pet
rem 桌面宠物：独立透明覆盖层（无窗口边框），后端没在跑时会自动拉起
if not "%~2"=="" goto :pet_console
echo [启动] 桌面宠物 Universal Agent ...
if exist "%PYW%" (
    start "" "%PYW%" -m universal_agent.interfaces.desktop.pet
) else (
    start "" "%PY%" -m universal_agent.interfaces.desktop.pet
)
echo [完成] 桌宠已启动：Alt+空格 让它做事，点一下打开工作台，Esc 叫停。
exit /b 0

:pet_console
"%PY%" -m universal_agent.interfaces.desktop.pet %REST%
exit /b %errorlevel%

rem ------------------------------------------------------------
:stop
rem 显式停止当前数据目录的后端进程
"%PY%" -m universal_agent.interfaces.desktop.desktop --stop %REST%
exit /b %errorlevel%

rem ------------------------------------------------------------
:status
rem 查询后端是否在运行
"%PY%" -m universal_agent.interfaces.desktop.desktop --status %REST%
exit /b %errorlevel%

rem ------------------------------------------------------------
:help
echo Universal Agent 快捷启动
echo.
echo   start.bat                 启动桌面端（等同于 start.bat desktop）
echo   start.bat web             开发联调：后端 :8000 + 前端 Vite :5173
echo   start.bat api [参数]      独立后端，默认 --port 8000
echo   start.bat chat            交互式对话（personal 配置，同 personal）
echo   start.bat personal        个人助理（profiles\personal.yaml）
echo   start.bat local           本机开发（profiles\local.yaml）
echo   start.bat headless "任务" 无头一次性任务（默认只读）
echo   start.bat build           构建前端 frontend\dist
echo   start.bat status          查看后端运行状态
echo   start.bat stop            停止后端
echo   start.bat pet             桌面宠物（透明覆盖层桌宠）
echo   start.bat pet --install-autostart   开机只启动桌宠（不弹工作台，点桌宠再开）
echo   start.bat pet --uninstall-autostart 取消开机自启
echo   start.bat pet --autostart-status    查看开机自启状态
echo.
echo 示例：
echo   start.bat desktop --debug
echo   start.bat api --port 9000
echo   start.bat headless "把 docs 下的 markdown 汇总成一份摘要"
echo   start.bat chat --help
echo   start.bat pet --no-spawn
echo.
exit /b 0

:help_err
echo 可用模式: desktop ^| web ^| api ^| chat ^| personal ^| local ^| headless ^| build ^| status ^| stop ^| pet ^| help
exit /b 1
