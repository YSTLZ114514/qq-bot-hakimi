@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"

set "INSTALL_PS1="
if exist "%~dp0installer\install.ps1" set "INSTALL_PS1=%~dp0installer\install.ps1"
if not defined INSTALL_PS1 if exist "%~dp0installer\windows\scripts\install.ps1" set "INSTALL_PS1=%~dp0installer\windows\scripts\install.ps1"
if not defined INSTALL_PS1 goto :missing_script

powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%INSTALL_PS1%"
set "RC=%ERRORLEVEL%"
echo.
pause
exit /b %RC%

:missing_script
echo [Error] Missing file: installer\install.ps1 (or installer\windows\scripts\install.ps1)
echo Please extract the complete ZIP archive before running.
echo.
pause
exit /b 1
