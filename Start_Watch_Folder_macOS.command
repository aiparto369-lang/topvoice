#!/bin/bash
cd "$(dirname "$0")"
export PATH="/opt/homebrew/bin:/usr/local/bin:$PATH"

echo "=================================================================="
echo "  ⚡ TOPVOICE AI — Zero-Click Watch Folder (macOS)"
echo "=================================================================="
echo "Input Folder:  Auto_Process/Input"
echo "Output Folder: Auto_Process/Output"
echo "Press Ctrl+C to stop the daemon."
echo ""

python3 voice_signature_engine.py --watch-folder
