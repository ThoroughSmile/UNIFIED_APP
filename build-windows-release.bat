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
echo Build did not complete.
echo Full diagnostic log: "%~dp0build-windows-release.log"
if exist "%~dp0build-windows-release.log" start "" notepad.exe "%~dp0build-windows-release.log"
pause
exit /b 1
