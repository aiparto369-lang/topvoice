#!/bin/bash
# Build the macOS .app bundle.
#
# This has to run on macOS. PyInstaller freezes the interpreter and native
# libraries of the machine it runs on, so a .app cannot be produced from
# Windows or Linux - there is no cross-compilation path.
set -euo pipefail
cd "$(dirname "$0")/.."

echo "==================================================================="
echo "  Building the macOS distribution"
echo "==================================================================="

if [[ "$(uname)" != "Darwin" ]]; then
    echo "[ERROR] This script must run on macOS."
    echo "        PyInstaller cannot cross-compile a .app from another platform."
    exit 1
fi

command -v python3 >/dev/null || { echo "[ERROR] python3 not found."; exit 1; }

echo "[1/4] Installing build and runtime requirements..."
python3 -m pip install --upgrade pip >/dev/null
python3 -m pip install -r requirements.txt "pyinstaller>=6.0"

echo "[2/4] Running the test suite..."
command -v ffmpeg >/dev/null || { echo "[ERROR] ffmpeg not found: brew install ffmpeg"; exit 1; }
python3 test_suite.py

echo "[3/4] Building..."
rm -rf dist
python3 -m PyInstaller --noconfirm --distpath dist --workpath build/work packaging/topvoice.spec

echo "[4/4] Smoke-testing the bundle..."
python3 packaging/smoke_test.py "dist/TOPVOICE AI.app"

# PyInstaller's scratch directory holds a copy of the binaries with no
# interpreter beside them; left in place it looks like a second, broken build.
rm -rf build/work

APP="dist/TOPVOICE AI.app"
if [[ -d "$APP" ]]; then
    # Unsigned bundles are quarantined on first open; this makes a locally built
    # copy runnable without the "damaged" dialog. A distributed build should be
    # signed and notarised instead.
    xattr -cr "$APP" || true
    echo
    echo "Done.  $APP"
    echo "Size: $(du -sh "$APP" | cut -f1)"
    echo
    echo "To hand it to someone else, make a disk image:"
    echo "  hdiutil create -volname 'TOPVOICE AI' -srcfolder '$APP' -ov -format UDZO dist/TOPVOICE-AI.dmg"
    echo
    echo "FFmpeg is not bundled. Users install it with:  brew install ffmpeg"
else
    echo "[ERROR] The build did not produce an .app bundle."
    exit 1
fi
