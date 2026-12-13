@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set "PYTHON=.venv\Scripts\python.exe"
if exist "%PYTHON%" goto ready
for %%P in (py python python3) do (
    call %%P -c "import sys, venv; sys.exit(sys.version_info < (3, 10))" >nul 2>&1
    if not errorlevel 1 (
        call %%P -m venv .venv
        if errorlevel 1 goto failed
        goto ready
    )
)
echo Python 3.10+ with venv not found. Install Python from https://www.python.org/downloads/windows/
echo Select "Add python.exe to PATH" and run start-laptop.cmd again.
goto failed
:ready
"%PYTHON%" -c "from websockets.asyncio.server import serve" 2>nul
if errorlevel 1 (
    "%PYTHON%" -m pip install "websockets>=14.2,<17"
    if errorlevel 1 goto failed
)
if not exist config.json (
    "%PYTHON%" monitor.py --setup
    if errorlevel 1 goto failed
)
"%PYTHON%" -u monitor.py --extension
if not errorlevel 1 exit /b 0
:failed
pause
exit /b 1
