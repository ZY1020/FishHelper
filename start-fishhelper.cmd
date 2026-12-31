@echo off
setlocal
cd /d "%~dp0"
echo FishHelper - http://127.0.0.1:8765/workbench
echo Leave this window open while using FishHelper.
set "PYTHONPATH=%CD%\backend"
if exist "backend\.venv\Scripts\python.exe" (
  "backend\.venv\Scripts\python.exe" -m fishhelper
) else (
  python -c "import site,runpy; site.addsitedir('data/agent-deps'); runpy.run_module('fishhelper', run_name='__main__')"
)
if errorlevel 1 pause
