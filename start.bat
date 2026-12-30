@echo off
setlocal
cd /d "%~dp0"

if not exist "backend\.venv\Scripts\python.exe" (
    echo Run setup.bat first.
    pause
    exit /b 1
)

"backend\.venv\Scripts\python.exe" backend\verify_bundled_runtime.py
if errorlevel 1 (
    echo The bundled llama.cpp CPU runtime is missing or failed verification.
    echo Re-extract the latest UNIFIED_APP main-branch repository ZIP and run setup.bat.
    pause
    exit /b 1
)
if not exist "frontend\node_modules" (
    echo Frontend dependencies are missing. Run setup.bat first.
    pause
    exit /b 1
)

if not exist "frontend\src-tauri\binaries\workspace-backend-x86_64-pc-windows-msvc.exe" (
    echo The desktop backend sidecar is missing. Run setup.bat to build it, then start.bat.
    pause
    exit /b 1
)

"%~dp0backend\.venv\Scripts\python.exe" -c "import psutil, keyring, PyInstaller" >nul 2>nul
if errorlevel 1 (
    echo Backend dependencies have changed. Run setup.bat again, then start.bat.
    pause
    exit /b 1
)

where cargo >nul 2>nul
if errorlevel 1 (
    echo Rust 1.94 or newer is required to run the desktop app from source.
    echo Install Rust from https://rustup.rs, then run start.bat again.
    pause
    exit /b 1
)
where rustc >nul 2>nul
if errorlevel 1 (
    echo The Rust compiler was not found. Install Rust 1.94 or newer from https://rustup.rs.
    pause
    exit /b 1
)
for /f "tokens=2" %%v in ('rustc --version') do set "RUST_VERSION=%%v"
powershell -NoProfile -Command "$version=[version]('%RUST_VERSION%'.Split('-')[0]); if ($version -lt [version]'1.94.0') { exit 1 }"
if errorlevel 1 (
    echo Rust 1.94 or newer is required. Update Rust with rustup, then run start.bat again.
    pause
    exit /b 1
)

if not defined LOCALAPPDATA set "LOCALAPPDATA=%TEMP%"
set "LOG_DIR=%LOCALAPPDATA%\Local AI Workspace\logs"
if not exist "%LOG_DIR%" mkdir "%LOG_DIR%"
set "WORKSPACE_DESKTOP_LOG=%LOG_DIR%\desktop-dev.log"

echo Launching the Local AI Workspace desktop app...
echo Startup output is also being saved to:
echo %WORKSPACE_DESKTOP_LOG%
echo.
pushd "%~dp0frontend"
powershell -NoProfile -ExecutionPolicy Bypass -Command "& { npm run desktop:dev 2>&1 | Tee-Object -FilePath $env:WORKSPACE_DESKTOP_LOG; exit $LASTEXITCODE }"
set "RESULT=%ERRORLEVEL%"
popd

echo.
if "%RESULT%"=="0" (
    echo The desktop app session ended.
) else (
    echo The desktop app stopped with exit code %RESULT%.
)
echo Startup log: %WORKSPACE_DESKTOP_LOG%
echo This window will remain open so startup errors are not lost.
pause
exit /b %RESULT%
