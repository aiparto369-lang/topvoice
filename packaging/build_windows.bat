@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0\.."
title TOPVOICE AI - build Windows distribution

echo ===================================================================
echo   Building the Windows distribution
echo ===================================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python was not found. Install it from https://www.python.org/downloads/
    pause
    exit /b 1
)

echo [1/4] Installing build and runtime requirements...
python -m pip install --upgrade pip >nul
python -m pip install -r requirements.txt pyinstaller>=6.0
if errorlevel 1 (
    echo [ERROR] Could not install the requirements.
    pause
    exit /b 1
)

echo [2/4] Running the test suite...
python test_suite.py
if errorlevel 1 (
    echo [ERROR] Tests failed. The build was stopped on purpose.
    pause
    exit /b 1
)

echo [3/4] Building...
rmdir /s /q dist 2>nul
python -m PyInstaller --noconfirm --distpath dist --workpath build\work packaging\topvoice.spec
if errorlevel 1 (
    echo [ERROR] The build failed.
    pause
    exit /b 1
)

echo [4/4] Smoke-testing the bundle...
python packaging\smoke_test.py "dist\TOPVOICE AI"
if errorlevel 1 (
    echo [ERROR] The bundle was built but does not work. Not shipping it.
    pause
    exit /b 1
)

echo.
echo Done.  dist\TOPVOICE AI\
echo Ship that whole folder. FFmpeg is not bundled: users install it with
echo   winget install Gyan.FFmpeg
echo.
pause
endlocal
