# -*- mode: python ; coding: utf-8 -*-
"""
PyInstaller spec for TOPVOICE AI.

One spec drives both platforms: `pyinstaller build/topvoice.spec` produces a
folder distribution on Windows and a .app bundle on macOS. A folder rather than
a single file is deliberate - a one-file build unpacks itself to a temp
directory on every launch, which for a ~300 MB payload means a visible delay
each time and a second copy on disk.

FFmpeg is not bundled. It stays an external dependency the launcher checks for
and explains how to install, which keeps the distribution MIT rather than
inheriting the GPL of a bundled ffmpeg binary.

ساخته شده توسط تیم اوراتوس
"""
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules

ROOT = Path(SPECPATH).parent
IS_MAC = sys.platform == "darwin"

# Presets and the user guide travel with the application, not beside it: the
# app resolves them relative to its own location, so they have to be inside.
datas = [
    (str(ROOT / "presets"), "presets"),
    (str(ROOT / "docs" / "guide.html"), "docs"),
    (str(ROOT / "README.md"), "."),
    (str(ROOT / "LICENSE"), "."),
]

# customtkinter ships its themes and fonts as package data; without these the
# window comes up unstyled.
datas += collect_data_files("customtkinter")
datas += collect_data_files("librosa")
datas += collect_data_files("soundfile")

hiddenimports = [
    "scipy.signal",
    "scipy.special",
    "soundfile",
    "soxr",
    "lazy_loader",
    "pooch",
    # audioread is deliberately absent: librosa only reaches for it when
    # soundfile cannot open a file, and every path here goes through ffmpeg
    # first. Listing it as a hidden import fails the build when it is not
    # installed, which is the common case.
]
# librosa reaches for its submodules lazily, so PyInstaller's import scan misses
# them. numba and llvmlite are deliberately NOT collected wholesale: numba
# exposes 741 submodules including numba.cuda.*, and probing those makes
# PyInstaller follow optional GPU integrations into torch, torchvision, opencv
# and av - none of which this application imports. PyInstaller's own hooks
# already cover the parts of numba that librosa actually reaches.
hiddenimports += collect_submodules("librosa")

excludes = [
    # Notebook and plotting stacks: never imported, individually enormous.
    "matplotlib", "IPython", "notebook", "jupyter", "pytest",
    "PyQt5", "PyQt6", "PySide2", "PySide6", "tornado", "zmq",
    "pandas", "sympy", "docutils", "setuptools", "pip",
    # Machine-learning and vision packages that happen to be installed in this
    # environment. Nothing here imports them; without these lines PyInstaller
    # follows numba's optional CUDA integration into torch and ships gigabytes.
    "torch", "torchvision", "torchaudio", "cv2", "av", "tensorflow",
    "sklearn.datasets", "sklearn.externals",
    # numba's own submodules are deliberately NOT excluded. Cutting numba.cuda
    # looked harmless - nothing here uses a GPU - but numba's import machinery
    # reaches for numba._devicearray regardless, and the bundle then failed at
    # runtime with ModuleNotFoundError the moment anything called librosa.
    # The gigabyte of torch came from collect_submodules() probing those
    # modules, not from shipping them, and that call is already gone.
]

# Two entry points, one payload: the windowed studio and a console binary for
# the command line. They are NOT combined with MERGE. MERGE strips the second
# analysis down to what the first does not already carry, which is correct when
# each gets its own COLLECT - but both live in one folder here, and the
# resulting binary segfaulted the moment it touched librosa's native
# extensions. Letting each analysis stay complete and handing both to a single
# COLLECT costs nothing: identical files are written once.
a = Analysis(
    [str(ROOT / "studio_app.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

cli = Analysis(
    [str(ROOT / "voice_signature.py")],
    pathex=[str(ROOT)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=0,
)

pyz = PYZ(a.pure)
pyz_cli = PYZ(cli.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="TOPVOICE AI",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,          # a GUI app; the launcher scripts carry the console
    disable_windowed_traceback=False,
    argv_emulation=IS_MAC,  # lets macOS "open with" pass files to the app
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

exe_cli = EXE(
    pyz_cli,
    cli.scripts,
    [],
    exclude_binaries=True,
    name="topvoice-cli",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=True,           # the command line needs one
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    exe_cli,
    cli.binaries,
    cli.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="TOPVOICE AI",
)

if IS_MAC:
    app = BUNDLE(
        coll,
        name="TOPVOICE AI.app",
        icon=None,
        bundle_identifier="ai.topvoice.studio",
        info_plist={
            "CFBundleName": "TOPVOICE AI",
            "CFBundleDisplayName": "TOPVOICE AI",
            "CFBundleShortVersionString": "1.1.0",
            "CFBundleVersion": "1.1.0",
            "NSHighResolutionCapable": True,
            "NSHumanReadableCopyright": "Oratus Team - MIT License",
            # Reading a file the user picked is the whole point of the app; macOS
            # 13+ prompts for these the first time a folder is touched.
            "NSDesktopFolderUsageDescription":
                "برای خواندن و نوشتن فایل‌های صوتی که خودتان انتخاب می‌کنید.",
            "NSDocumentsFolderUsageDescription":
                "برای خواندن و نوشتن فایل‌های صوتی که خودتان انتخاب می‌کنید.",
            "NSDownloadsFolderUsageDescription":
                "برای خواندن و نوشتن فایل‌های صوتی که خودتان انتخاب می‌کنید.",
        },
    )
