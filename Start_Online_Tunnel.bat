@echo off
chcp 65001 >nul
setlocal
cd /d "%~dp0"
title TOPVOICE AI - Online Tunnel

echo ===================================================================
echo   TOPVOICE AI - Instant Cloudflare Online Tunnel
echo   Built by the Oratus Team
echo ===================================================================
echo.

if not exist cloudflared.exe (
    echo [SETUP] Downloading Cloudflare Tunnel binary...
    python -c "import urllib.request; urllib.request.urlretrieve('https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe', 'cloudflared.exe')"
)

echo Starting local server in background if not already active...
start "" /B python web/server.py

timeout /t 2 >nul

echo.
echo ===================================================================
echo   Connecting to Cloudflare Edge Network...
echo   Your public HTTPS URL will appear below:
echo ===================================================================
echo.

.\cloudflared.exe tunnel --url http://127.0.0.1:8000
