@echo off
setlocal
cd /d "%~dp0"
set PYTHONUTF8=1
set "PYTHON=.venv\Scripts\python.exe"
if not exist "%PYTHON%" (
    py -3 -m venv .venv
    if errorlevel 1 goto failed
)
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
