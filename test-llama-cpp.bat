@echo off
setlocal
cd /d "%~dp0"

if not exist "backend\.venv\Scripts\python.exe" (
    echo Workspace backend environment is missing. Run setup.bat first.
    pause
    exit /b 1
)

"backend\.venv\Scripts\python.exe" "backend\smoke_test_llama_cpp.py"
set "RESULT=%ERRORLEVEL%"

echo.
if "%RESULT%"=="0" (
    echo llama.cpp smoke test passed.
) else (
    echo llama.cpp smoke test failed. See the diagnostic above.
)
pause
exit /b %RESULT%
