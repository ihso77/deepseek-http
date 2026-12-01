@echo off
setlocal
cd /d "%~dp0"

echo ============================================
echo   Hi - Local Run (UI + Agent)
echo ============================================
echo.

set "TOKEN=%~1"
if "%TOKEN%"=="" (
  set /p TOKEN=Enter agent token (hi_...): 
)

if "%TOKEN%"=="" (
  echo Token is required.
  pause
  exit /b 1
)

echo.
echo Starting Agent on http://127.0.0.1:8767 ...
start "Hi Agent" cmd /k "cd /d ""%~dp0"" && python hi_agent.py --token %TOKEN%"

timeout /t 2 /nobreak >nul

echo Starting Hi UI on http://127.0.0.1:8766 ...
start "Hi Local UI" cmd /k "cd /d ""%~dp0"" && python -c ""import sys; sys.path.insert(0,'api'); from app import app; from wsgiref.simple_server import make_server; print('Open http://127.0.0.1:8766'); make_server('127.0.0.1',8766,app).serve_forever()"""

timeout /t 2 /nobreak >nul

echo Opening browser...
start http://127.0.0.1:8766

echo.
echo Two windows opened: Hi Agent and Hi Local UI.
echo Keep them open while using Hi.
echo In the browser: Agent -^> paste the same token -^> Connect.
echo.
pause
