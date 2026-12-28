@echo off
chcp 65001 >nul
setlocal EnableExtensions
cd /d "%~dp0\.."

echo ============================================================
echo   原地更新 Universal Agent（免安装向导、不动用户数据）
echo ============================================================
echo.

set "PY=%CD%\.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"

"%PY%" "%~dp0update.py" %*
if errorlevel 1 (
    echo.
    echo [更新失败] 请看上方错误提示。
    pause
    exit /b 1
)

echo.
pause
exit /b 0
