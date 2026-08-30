@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title TOPVOICE AI - Web Studio

echo ===================================================================
echo   TOPVOICE AI - Web Studio ^& Online Mastering Server
echo   Built by the Oratus Team
echo ===================================================================
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python was not found on this system.
    echo Install it from https://www.python.org/downloads/
    pause
    exit /b 1
)

where ffmpeg >nul 2>&1
if errorlevel 1 (
    echo [ERROR] FFmpeg was not found on PATH.
    echo Install it with: winget install Gyan.FFmpeg
    pause
    exit /b 1
)

python -c "import fastapi, uvicorn, numpy, scipy, soundfile, librosa" >nul 2>&1
if errorlevel 1 (
    echo [SETUP] Installing web requirements, please wait...
    python -m pip install -r requirements.txt fastapi uvicorn[standard] python-multipart httpx
)

echo.
echo Starting Web Server at http://127.0.0.1:8000 ...
echo Press Ctrl+C to stop.
echo.

start "" http://127.0.0.1:8000
python web/server.py
