@echo off
setlocal
cd /d "%~dp0"

if not exist ".venv\Scripts\python.exe" (
  echo [ERROR] .venv not found. Run SETUP.cmd first.
  pause
  exit /b 1
)
if not exist ".env" (
  echo [ERROR] .env not found. Run SETUP.cmd first.
  pause
  exit /b 1
)

set HOST=127.0.0.1
set PORT=7863

echo Starting MiraiHub WD on http://%HOST%:%PORT%
echo Admin: http://%HOST%:%PORT%/admin/
echo.
echo Keep this window open. Ctrl+C to stop.
echo.

start "" http://%HOST%:%PORT%/admin/
".venv\Scripts\python.exe" main.py --host %HOST% --port %PORT%

echo.
echo Gateway exited. Press any key to close.
pause >nul
