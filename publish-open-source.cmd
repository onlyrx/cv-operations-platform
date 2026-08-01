@echo off
setlocal
cd /d "%~dp0"
powershell -NoProfile -ExecutionPolicy Bypass -File "%~dp0scripts\publish-open-source.ps1"
if errorlevel 1 (
  echo.
  echo Publish failed. Review the message above; no data was uploaded after a failed check.
) else (
  echo.
  echo Publish completed.
)
pause

