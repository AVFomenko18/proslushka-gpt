@echo off
cd /d "%~dp0"

if not exist venv (
    echo Создаю виртуальное окружение...
    python -m venv venv
)

echo Устанавливаю зависимости...
venv\Scripts\python.exe -m pip install --upgrade pip
venv\Scripts\python.exe -m pip install -r requirements.txt

if not exist .env (
    copy .env.example .env
    echo.
    echo Создан файл .env — открой его и заполни ключи перед запуском.
)

echo.
echo Готово. Заполни .env, затем запусти start.bat
pause
