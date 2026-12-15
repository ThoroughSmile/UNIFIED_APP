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

"%~dp0backend\.venv\Scripts\python.exe" -c "import psutil, keyring" >nul 2>nul
if errorlevel 1 (
    echo Backend dependencies have changed. Run setup.bat again, then start.bat.
    pause
    exit /b 1
)

start "Local AI Workspace - Backend" "%~dp0run-backend.bat"
start "Local AI Workspace - Frontend" "%~dp0run-frontend.bat"

echo Waiting for the backend and frontend to become ready...
powershell -NoProfile -ExecutionPolicy Bypass -Command "$deadline=(Get-Date).AddSeconds(45); do { try { $b=Invoke-WebRequest -UseBasicParsing http://127.0.0.1:8000/api/health -TimeoutSec 2; $f=Invoke-WebRequest -UseBasicParsing http://127.0.0.1:5173 -TimeoutSec 2; if ($b.StatusCode -eq 200 -and $f.StatusCode -eq 200) { exit 0 } } catch {}; Start-Sleep -Milliseconds 500 } while ((Get-Date) -lt $deadline); exit 1"
if errorlevel 1 (
    echo The workspace services did not become ready in time.
    echo Check the Backend and Frontend windows for startup errors.
    pause
    exit /b 1
)
start "" "http://127.0.0.1:5173"
