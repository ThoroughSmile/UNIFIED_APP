@echo off
setlocal
cd /d "%~dp0"
set "APP=%~dp0portable\\local-ai-workspace.exe"
if not exist "%APP%" (
    echo The portable Local AI Workspace application is missing.
    echo Download the latest UNIFIED_APP Code ZIP from:
    echo https://github.com/ThoroughSmile/UNIFIED_APP
    pause
    exit /b 1
)
start "" "%APP%"
exit /b 0
