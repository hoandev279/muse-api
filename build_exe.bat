@echo off
setlocal
cd /d "%~dp0"

where python >nul 2>nul
if errorlevel 1 (
    echo [LOI] Khong tim thay Python. Hay chay setup_windows.bat truoc.
    pause
    exit /b 1
)

echo [1/2] Cai PyInstaller neu chua co...
python -m pip install pyinstaller
if errorlevel 1 goto :failed

echo [2/2] Dong goi MuseMediaGenerator.exe...
python packaging\build_exe.py %*
if errorlevel 1 goto :failed

echo.
echo Xong. File nam trong thu muc dist\
pause
exit /b 0

:failed
echo.
echo [LOI] Dong goi that bai. Xem thong bao phia tren.
pause
exit /b 1
