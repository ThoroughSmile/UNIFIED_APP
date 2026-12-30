@echo off
setlocal
cd /d "%~dp0"

echo ========================================
echo Local AI Workspace - First-time setup
echo ========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo Python was not found. Install Python 3.11 or newer.
    pause
    exit /b 1
)
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
    echo Python 3.11 or newer is required.
    pause
    exit /b 1
)

echo Verifying the repository-bundled llama.cpp CPU runtime...
python backend\verify_bundled_runtime.py
if errorlevel 1 (
    echo The repository ZIP is missing or has an invalid llama.cpp runtime payload.
    echo Download the latest UNIFIED_APP Code ZIP from the main branch and extract it again.
    pause
    exit /b 1
)

where node >nul 2>nul
if errorlevel 1 (
    echo Node.js was not found. Install Node.js 22.12 or newer.
    pause
    exit /b 1
)
node -e "const v=process.versions.node.split('.').map(Number); if (!(v[0] > 22 || (v[0] === 22 && v[1] >= 12))) process.exit(1)"
if errorlevel 1 (
    echo Node.js 22.12 or newer is required.
    pause
    exit /b 1
)

where npm >nul 2>nul
if errorlevel 1 (
    echo npm was not found. Reinstall Node.js with npm included.
    pause
    exit /b 1
)

if not exist "backend\.venv\Scripts\python.exe" (
    echo Creating Python environment...
    python -m venv backend\.venv
    if errorlevel 1 goto :failed
)

echo Installing Python and desktop packaging dependencies...
"backend\.venv\Scripts\python.exe" -m pip install -r backend\requirements-build.txt
if errorlevel 1 goto :failed

echo Installing frontend dependencies...
pushd frontend
call npm install
if errorlevel 1 (
    popd
    goto :failed
)
popd

echo Building the desktop backend sidecar...
pushd frontend
call npm run build:sidecar
if errorlevel 1 (
    popd
    goto :failed
)
popd

echo.
echo Setup completed. Double-click start.bat to open the workspace.
pause
exit /b 0

:failed
echo.
echo Setup did not complete. Read the error above, correct it, and run setup.bat again.
pause
exit /b 1
