@echo off
setlocal
cd /d "%~dp0"

rem Detect a missing or incomplete setup and repair it automatically.
set "NEEDS_SETUP=0"
if not exist "backend\.venv\Scripts\python.exe" set "NEEDS_SETUP=1"
if not exist "frontend\node_modules\" set "NEEDS_SETUP=1"
if exist "frontend\node_modules\" (
    call npm --prefix frontend ls react react-dom vite @vitejs/plugin-react @lmstudio/sdk --depth=0 >nul 2>nul
    if errorlevel 1 set "NEEDS_SETUP=1"
)

if exist "backend\.venv\Scripts\python.exe" (
    "%~dp0backend\.venv\Scripts\python.exe" -c "import fastapi,httpx,psutil,uvicorn" >nul 2>nul
    if errorlevel 1 set "NEEDS_SETUP=1"
)

if "%NEEDS_SETUP%"=="1" (
    echo Workspace setup is missing or incomplete. Running setup.bat automatically...
    call "%~dp0setup.bat" /auto
    if errorlevel 1 (
        echo.
        echo Automatic setup failed. Install or repair Python 3.11+ and Node.js 22.12+, then run setup.bat manually.
        pause
        exit /b 1
    )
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
