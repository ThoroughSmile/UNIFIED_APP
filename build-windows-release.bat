@echo off
setlocal
cd /d "%~dp0"
set "BUILD_SCRIPT=%~dp0build-windows-release.ps1"

rem Parse with the exact Windows PowerShell 5.1 runtime used for the build.
rem This catches syntax errors before any build step can start.
powershell.exe -NoLogo -NoProfile -Command "$tokens=$null; $parseErrors=$null; [void][System.Management.Automation.Language.Parser]::ParseFile($env:BUILD_SCRIPT, [ref]$tokens, [ref]$parseErrors); if ($parseErrors.Count -gt 0) { $parseErrors | ForEach-Object { Write-Host ('PowerShell syntax error: ' + $_.Message + ' at line ' + $_.Extent.StartLineNumber) -ForegroundColor Red }; exit 1 }"
if errorlevel 1 goto :syntax_failed

powershell.exe -NoLogo -NoProfile -ExecutionPolicy Bypass -File "%BUILD_SCRIPT%" %*
if errorlevel 1 goto :failed

echo.
echo Build completed. Opening the release-output folder.
start "" explorer.exe "%~dp0release-output"
pause
exit /b 0

:syntax_failed
echo.
echo Build script syntax validation failed. No build was started.
echo The build-windows-release.ps1 file must be corrected before running.
pause
exit /b 1

:failed
echo.
echo Build did not complete.
echo Diagnostic log is saved at: "%~dp0build-windows-release.log"
echo The log was not opened automatically. Open it manually only when diagnostics are needed.
pause
exit /b 1
