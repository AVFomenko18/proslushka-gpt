@echo off
cd /d "%~dp0"

if not exist venv (
    echo Сначала запусти install.bat
    pause
    exit /b 1
)

start "" http://localhost:9200
venv\Scripts\python.exe -m uvicorn server:app --host 0.0.0.0 --port 9200
pause
