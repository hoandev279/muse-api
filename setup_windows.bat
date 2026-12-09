@echo off
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [LOI] Khong tim thay Python trong PATH. Hay cai Python 3.11 tro len.
    pause
    exit /b 1
)

echo [1/1] Cai thu vien Muse Video Generator va CloakBrowser...
python -m pip install -e ".[ui]"
if errorlevel 1 goto :failed

echo.
echo Da cai xong. Tu lan sau chi can mo start_app.bat.
echo CloakBrowser se tu tai binary da patch trong lan chay client that dau tien.
pause
exit /b 0

:failed
echo.
echo [LOI] Cai dat khong thanh cong. Xem thong bao phia tren.
pause
exit /b 1
