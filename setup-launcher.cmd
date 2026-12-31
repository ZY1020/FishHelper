@echo off
setlocal
cd /d "%~dp0" || exit /b 1
python -I -B backend\launcher.py --register
if errorlevel 1 (
  echo Could not register FishHelper. Check the Python installation and paths.
  pause
  exit /b 1
)
echo Ready. Reload FishHelper from chrome://extensions/.
pause
