@echo off
chcp 65001 >nul
cd /d "%~dp0"
set PYTHONUTF8=1
set PYTHONIOENCODING=utf-8

where python >nul 2>nul
if errorlevel 1 (
  echo [ERROR] Python 3.11+ not found in PATH.
  pause
  exit /b 1
)

python -c "import requests, yaml" >nul 2>nul
if errorlevel 1 (
  echo Installing dependencies...
  pip install -r requirements.txt
)

start "" http://127.0.0.1:9528/
python dashboard.py
pause