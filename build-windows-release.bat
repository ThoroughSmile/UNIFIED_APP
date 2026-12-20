@echo off
setlocal
cd /d "%~dp0"
powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%~dp0build-windows-release.ps1" %*
if errorlevel 1 goto :failed

echo.
echo Build completed. Open the release-output folder for both deliverables.
pause
exit /b 0

:failed
echo.
echo Build did not complete. Read the error above.
pause
exit /b 1
