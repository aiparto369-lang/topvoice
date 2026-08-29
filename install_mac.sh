#!/bin/bash
echo "=== TOPVOICE AI — macOS One-Click Setup ==="
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

# Make .command files executable
chmod +x Start_Studio_macOS.command Start_Watch_Folder_macOS.command install_mac.sh

# Install Homebrew if needed
if ! command -v brew >/dev/null 2>&1; then
    echo "Homebrew not found. Please install Homebrew or install ffmpeg manually."
else
    if ! command -v ffmpeg >/dev/null 2>&1; then
        echo "Installing FFmpeg via Homebrew..."
        brew install ffmpeg
    fi
fi

# Install Python packages
python3 -m pip install -r requirements.txt

echo "=== Setup complete! Double click 'Start_Studio_macOS.command' to launch ==="
