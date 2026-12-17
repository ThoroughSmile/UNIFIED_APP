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

echo Launching the Local AI Workspace desktop app...
echo The Tauri host starts the backend and opens the native desktop window.
pushd "%~dp0frontend"
call npm run desktop:dev
set "RESULT=%ERRORLEVEL%"
popd
exit /b %RESULT%
