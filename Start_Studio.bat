@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title TOPVOICE AI - Studio

echo ===================================================================
echo   TOPVOICE AI - Voice Mastering ^& Video Retouch Studio
echo   Built by the Oratus Team
echo ===================================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python was not found on this system.
    echo Install it from https://www.python.org/downloads/
    echo Make sure you tick "Add Python to PATH" during setup.
    echo.
    pause
    exit /b 1
)

where ffmpeg >nul 2>&1
if errorlevel 1 (
    echo [ERROR] FFmpeg was not found. Nothing can be processed without it.
    echo.
    echo   winget install Gyan.FFmpeg
    echo.
    echo Or download it from https://ffmpeg.org/download.html
    echo Close this window and reopen it after installing.
    echo.
    pause
    exit /b 1
)

python -c "import customtkinter, numpy, scipy, soundfile, librosa" >nul 2>&1
if errorlevel 1 (
    echo [SETUP] Installing the required Python packages, please wait...
    python -m pip install -r requirements.txt
    if errorlevel 1 (
        echo [ERROR] Package installation failed.
        pause
        exit /b 1
    )
)

echo [RUN] Starting TOPVOICE AI ...
python studio_app.py
if errorlevel 1 (
    echo.
    echo [ERROR] The application exited with an error. See the message above.
    pause
)
endlocal
