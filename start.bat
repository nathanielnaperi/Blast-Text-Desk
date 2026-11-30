@echo off
cd /d "%~dp0"
if not exist .venv\Scripts\python.exe (
  py -m venv .venv
)
.venv\Scripts\python.exe -m pip install -q -r requirements.txt
set HAIL_OPEN=1
echo Blast is starting at http://127.0.0.1:8741
.venv\Scripts\python.exe -m uvicorn app.main:app --host 127.0.0.1 --port 8741
if errorlevel 1 pause
