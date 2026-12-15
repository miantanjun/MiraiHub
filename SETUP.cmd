@echo off
setlocal
cd /d "%~dp0"

echo ============================================
echo  MiraiHub WD edition - source setup
echo ============================================
echo.

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] python not found in PATH.
  echo         Install Python 3.11 or newer, tick "Add python.exe to PATH".
  echo.
  pause
  exit /b 1
)

for /f "tokens=*" %%v in ('python -c "import sys;print(sys.version.split()[0])"') do set PYVER=%%v
echo Python detected: %PYVER%
echo.

if not exist ".venv\Scripts\python.exe" (
  echo [1/3] Creating virtual environment .venv ...
  python -m venv .venv
  if errorlevel 1 (
    echo [ERROR] venv creation failed.
    pause
    exit /b 1
  )
) else (
  echo [1/3] .venv already exists, skip.
)

echo [2/3] Installing requirements ...
".venv\Scripts\python.exe" -m pip install -q --upgrade pip
".venv\Scripts\python.exe" -m pip install -q -r requirements.txt
if errorlevel 1 (
  echo [ERROR] pip install failed. Check network or use a mirror:
  echo         .venv\Scripts\python.exe -m pip install -r requirements.txt -i https://pypi.tuna.tsinghua.edu.cn/simple
  pause
  exit /b 1
)

echo [3/3] Preparing .env ...
if exist ".env" (
  echo       .env already exists, not touched.
) else (
  ".venv\Scripts\python.exe" make_env.py
  if errorlevel 1 (
    echo [ERROR] make_env.py failed.
    pause
    exit /b 1
  )
)

rem SQLite 不会自建库文件的父目录：目录缺失时启动期 init_db() 会把 30 次
rem 重试耗完、进程降级启动、每个请求 503，表现为“START.cmd 一直重试报错”。
rem make_env.py 里有建目录，但 .env 随包分发时上面会直接跳过它，所以这里兜一层。
if not exist "data" (
  echo       Creating data directory for SQLite ...
  mkdir "data"
)

echo.
echo ============================================
echo  Setup finished. Run START.cmd next.
echo  Admin page: http://127.0.0.1:7863/admin/
echo ============================================
pause
