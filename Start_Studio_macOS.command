#!/bin/bash
# ==============================================================================
# TOPVOICE AI — macOS Launcher (Apple Silicon & Intel)
# ==============================================================================

# Move to the script's directory
cd "$(dirname "$0")"

# Ensure standard macOS paths for Homebrew / MacPorts
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

echo "=================================================================="
echo "  ⚡ TOPVOICE AI — Neural Audio Studio (macOS Edition)"
echo "=================================================================="
echo ""

# Check Python 3
if command -v python3 >/dev/null 2>&1; then
    PYTHON_CMD="python3"
elif command -v python >/dev/null 2>&1; then
    PYTHON_CMD="python"
else
    echo "[Error] Python 3 was not found on your Mac."
    echo "Please install Python from https://www.python.org or via: brew install python"
    read -p "Press Enter to exit..."
    exit 1
fi

# Check FFmpeg
if ! command -v ffmpeg >/dev/null 2>&1; then
    echo "[Notice] FFmpeg is not in PATH. Attempting to locate Homebrew FFmpeg..."
    if [ -f "/opt/homebrew/bin/ffmpeg" ]; then
        export PATH="/opt/homebrew/bin:$PATH"
    elif [ -f "/usr/local/bin/ffmpeg" ]; then
        export PATH="/usr/local/bin:$PATH"
    else
        echo "[Warning] FFmpeg is required. You can install it with: brew install ffmpeg"
    fi
fi

# Check dependencies
$PYTHON_CMD -c "import customtkinter, numpy, scipy, soundfile, librosa" >/dev/null 2>&1
if [ $? -ne 0 ]; then
    echo "[Info] Installing required Python libraries (customtkinter, librosa, etc.)..."
    $PYTHON_CMD -m pip install -r requirements.txt
fi

echo "[Launching TOPVOICE AI Studio...]"
$PYTHON_CMD studio_app.py
