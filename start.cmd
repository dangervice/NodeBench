@echo off
cd /d "%~dp0"
python -B -c "import flask, browser, playwright.sync_api"
if errorlevel 1 (
  echo.
  echo Missing packages. Please run:  python -m pip install -r requirements.txt
  pause
  exit /b 1
)
start "" pythonw app.py
