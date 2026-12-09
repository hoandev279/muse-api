@echo off
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [LOI] Khong tim thay Python. Hay chay setup_windows.bat truoc.
    pause
    exit /b 1
)

echo Dang mo Muse Video Generator tai http://127.0.0.1:8331/
python run_ui.py
if errorlevel 1 (
    echo.
    echo [LOI] App da dung do loi. Neu chua cai, hay chay setup_windows.bat.
    pause
    exit /b 1
)
