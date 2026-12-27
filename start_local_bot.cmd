@echo off
setlocal
cd /d "%~dp0"
if errorlevel 1 goto failed
if exist ".venv\Scripts\python.exe" goto dependencies
py -3 -m venv ".venv"
if errorlevel 1 goto failed
:dependencies
if exist ".venv\.ecz-deps-installed" goto launch
".venv\Scripts\python.exe" -m pip install -r requirements.txt
if errorlevel 1 goto failed
type nul > ".venv\.ecz-deps-installed"
:launch
".venv\Scripts\python.exe" run_local_services.py --run --enable-test-send
if errorlevel 1 goto failed
exit /b 0
:failed
echo [LOCAL] Startup failed. See output above.
pause
exit /b 1
