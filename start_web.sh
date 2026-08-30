#!/usr/bin/env bash
set -e

DIR="$( cd "$( dirname "${BASH_SOURCE[0]}" )" >/dev/null 2>&1 && pwd )"
cd "$DIR"

echo "==================================================================="
echo "  TOPVOICE AI - Web Studio & Online Mastering Server"
echo "  Built by the Oratus Team"
echo "==================================================================="

if ! command -v ffmpeg &> /dev/null; then
    echo "[ERROR] FFmpeg was not found on PATH."
    echo "Install it via 'brew install ffmpeg' (macOS) or 'sudo apt install ffmpeg' (Linux)"
    exit 1
fi

pip install -q -r requirements.txt fastapi "uvicorn[standard]" python-multipart httpx

echo "Starting TOPVOICE AI Web Server..."
python web/server.py
