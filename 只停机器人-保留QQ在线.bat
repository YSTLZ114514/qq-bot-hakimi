@echo off
setlocal
cd /d "%~dp0"
set "PY=%~dp0.venv\Scripts\python.exe"
if not exist "%PY%" set "PY=python"
"%PY%" "%~dp0bot_runner.py" stop-all
if errorlevel 1 (
    echo Failed to stop bot services. SnowLuma was left running.
    pause
    exit /b 1
)
echo Bot and WebUI stopped. SnowLuma was left running.
timeout /t 3 >nul
