@echo off
setlocal
cd /d "%~dp0"

if not exist "backend\.venv\Scripts\python.exe" (
    echo Run setup.bat first.
    pause
    exit /b 1
)
if not exist "frontend\node_modules" (
    echo Frontend dependencies are missing. Run setup.bat first.
    pause
    exit /b 1
)

start "Local AI Workspace - Backend" "%~dp0run-backend.bat"
start "Local AI Workspace - Frontend" "%~dp0run-frontend.bat"
timeout /t 4 /nobreak >nul
start "" "http://127.0.0.1:5173"
