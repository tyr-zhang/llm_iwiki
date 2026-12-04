@echo off
rem Double-click this file to install iwiki on Windows.
rem A wrapper is needed because Windows may block .ps1 scripts by execution policy.
rem The bypass applies to this one PowerShell process only.
setlocal
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0install.ps1" %*
if errorlevel 1 (
  echo.
  echo Install failed. Read the messages above.
)
echo.
pause
endlocal
