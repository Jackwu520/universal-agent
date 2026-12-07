@echo off
cd /d "%~dp0"
".venv\Scripts\python.exe" -m universal_agent.product.desktop
if errorlevel 1 pause
