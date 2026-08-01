@echo off
setlocal
cd /d "%~dp0"
where docker >nul 2>nul
if errorlevel 1 (
  echo Docker Desktop is required. Install or start Docker Desktop first.
  pause
  exit /b 1
)
docker compose -f compose.local.yaml up --build -d
if errorlevel 1 (
  echo Startup failed. Review the Docker output above.
  pause
  exit /b 1
)
echo.
echo CV Operations Platform is ready at http://127.0.0.1:8088/
echo First login: admin / 123
echo The platform requires a new password before loading business modules.
start "" http://127.0.0.1:8088/
pause

