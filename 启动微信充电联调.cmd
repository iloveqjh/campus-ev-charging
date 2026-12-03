@echo off
setlocal
chcp 65001 >nul
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0open-wechat-demo.ps1" %*
set "EV_EXIT=%ERRORLEVEL%"
if not "%EV_EXIT%"=="0" if "%~1"=="" pause
exit /b %EV_EXIT%
