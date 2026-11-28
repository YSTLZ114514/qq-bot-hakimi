@echo off
chcp 65001 >nul
cd /d "%~dp0"
if exist ".venv\Scripts\python.exe" (
    ".venv\Scripts\python.exe" set_gemini_key.py
) else (
    python set_gemini_key.py
)
echo.
pause
