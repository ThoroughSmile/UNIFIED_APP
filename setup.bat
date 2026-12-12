@echo off
setlocal
cd /d "%~dp0"

set "SETUP_AUTOMATED=0"
if /i "%~1"=="/auto" set "SETUP_AUTOMATED=1"

echo ========================================
echo Local AI Workspace - First-time setup
echo ========================================
echo.

where python >nul 2>nul
if errorlevel 1 (
    echo Python was not found. Install Python 3.11 or newer.
    if "%SETUP_AUTOMATED%"=="0" pause
    exit /b 1
)
python -c "import sys; raise SystemExit(0 if sys.version_info >= (3, 11) else 1)"
if errorlevel 1 (
    echo Python 3.11 or newer is required.
    if "%SETUP_AUTOMATED%"=="0" pause
    exit /b 1
)

where node >nul 2>nul
if errorlevel 1 (
    echo Node.js was not found. Install Node.js 22.12 or newer.
    if "%SETUP_AUTOMATED%"=="0" pause
    exit /b 1
)
node -e "const v=process.versions.node.split('.').map(Number); if (!(v[0] > 22 || (v[0] === 22 && v[1] >= 12))) process.exit(1)"
if errorlevel 1 (
    echo Node.js 22.12 or newer is required.
    if "%SETUP_AUTOMATED%"=="0" pause
    exit /b 1
)

where npm >nul 2>nul
if errorlevel 1 (
    echo npm was not found. Reinstall Node.js with npm included.
    if "%SETUP_AUTOMATED%"=="0" pause
    exit /b 1
)

if not exist "backend\.venv\Scripts\python.exe" (
    echo Creating Python environment...
    python -m venv backend\.venv
    if errorlevel 1 goto :failed
)

echo Installing Python dependencies...
"backend\.venv\Scripts\python.exe" -m pip install -r backend\requirements.txt
if errorlevel 1 goto :failed

echo Installing frontend dependencies...
pushd frontend
if exist package-lock.json (
    call npm ci
) else (
    call npm install
)
if errorlevel 1 (
    popd
    goto :failed
)
popd

echo.
echo Setup completed. Double-click start.bat to open the workspace.
if "%SETUP_AUTOMATED%"=="0" pause
exit /b 0

:failed
echo.
echo Setup did not complete. Read the error above, correct it, and run setup.bat again.
if "%SETUP_AUTOMATED%"=="0" pause
exit /b 1
