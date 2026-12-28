@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0\.."

echo ============================================================
echo  构建 Universal Agent Windows 安装包
echo ============================================================
echo.

set "PY=%CD%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

echo [1/2] 打包桌面程序（前端构建 + PyInstaller + 启动自检）...
"%PY%" -m universal_agent.interfaces.desktop.pack
if errorlevel 1 (
    echo.
    echo [失败] 桌面程序打包未通过。
    pause
    exit /b 1
)

echo.
echo [2/2] 编译安装程序（Inno Setup 6）...
set "ISCC="
for %%P in ("%ProgramFiles(x86)%\Inno Setup 6\ISCC.exe" "%ProgramFiles%\Inno Setup 6\ISCC.exe" "%LOCALAPPDATA%\Programs\Inno Setup 6\ISCC.exe") do (
    if exist "%%~P" set "ISCC=%%~P"
)
if not defined ISCC (
    echo [错误] 未找到 Inno Setup 6。
    echo         请从 https://jrsoftware.org/isinfo.php 下载安装（免费），再重新运行本脚本。
    pause
    exit /b 1
)

rem 版本号直接读 pyproject.toml，避免升级后安装包名与打包产物不一致
for /f "usebackq delims=" %%V in (`"%PY%" -c "import tomllib,pathlib;print(tomllib.loads(pathlib.Path('pyproject.toml').read_text(encoding='utf-8'))['project']['version'])"`) do set "APP_VERSION=%%V"

"%ISCC%" /Q /DAppVersion=%APP_VERSION% "installer\UniversalAgent.iss"
if errorlevel 1 (
    echo.
    echo [失败] 安装程序编译未通过。
    pause
    exit /b 1
)

echo.
echo [完成] 安装包已生成：dist\UniversalAgent-%APP_VERSION%-win64-Setup.exe
echo         双击即可选择安装路径并安装，装完会自动创建桌面/开始菜单快捷方式。
pause
exit /b 0
