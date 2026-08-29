@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title TOPVOICE AI - Watch Folder

echo ===================================================================
echo   TOPVOICE AI - Zero-Click Watch Folder
echo ===================================================================
echo.
echo   Input   : Auto_Process\Input
echo   Output  : Auto_Process\Output
echo   Archive : Auto_Process\Archive
echo   Failed  : Auto_Process\Failed
echo.
echo   Drop audio or video files into the Input folder.
echo   Press Ctrl+C to stop.
echo.

where python >nul 2>&1
if errorlevel 1 (
    echo [ERROR] Python was not found. Install it from https://www.python.org/downloads/
    pause
    exit /b 1
)

where ffmpeg >nul 2>&1
if errorlevel 1 (
    echo [ERROR] FFmpeg was not found.  winget install Gyan.FFmpeg
    pause
    exit /b 1
)

python voice_signature_engine.py --watch-folder
pause
endlocal
