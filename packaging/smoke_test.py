#!/usr/bin/env python3
"""
Exercise a built bundle the way a user would.

A packaged application that opens a window has proved nothing. PyInstaller
bundles fail at *work* time, not start-up time: a native library that was never
collected, a lazily imported submodule that the analysis missed, a data file
resolved relative to the source tree. This ran against the first build and
caught exactly that - mastering and character rendering worked, while analysis
died with ModuleNotFoundError on a numba submodule an over-eager exclude had
removed.

    python packaging/smoke_test.py "dist/TOPVOICE AI"

Exits non-zero on the first failure so a build script can gate on it.

ساخته شده توسط تیم اوراتوس
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def cli_path(bundle: Path) -> Path:
    for name in ("topvoice-cli.exe", "topvoice-cli"):
        candidate = bundle / name
        if candidate.exists():
            return candidate
    # inside a macOS .app the binaries sit in Contents/MacOS
    for candidate in bundle.glob("Contents/MacOS/topvoice-cli"):
        return candidate
    raise SystemExit(f"no console binary found in {bundle}")


def run(cli: Path, *args: str, timeout: int = 300) -> subprocess.CompletedProcess:
    return subprocess.run([str(cli), *args], capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=timeout)


def make_source(path: Path) -> None:
    """A short speech-shaped tone, written without importing the audio stack."""
    import math
    import struct
    import wave

    rate, seconds = 48000, 4.0
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = bytearray()
        for i in range(int(rate * seconds)):
            t = i / rate
            v = (0.45 * math.sin(2 * math.pi * 130 * t)
                 + 0.20 * math.sin(2 * math.pi * 260 * t)
                 + 0.08 * math.sin(2 * math.pi * 1300 * t)
                 + 0.04 * math.sin(2 * math.pi * 2600 * t))
            v *= 0.55 + 0.45 * abs(math.sin(2 * math.pi * 3.0 * t))
            frames += struct.pack("<h", int(max(-1.0, min(1.0, v * 0.5)) * 32767))
        w.writeframes(bytes(frames))


def main() -> int:
    bundle = Path(sys.argv[1] if len(sys.argv) > 1 else "dist/TOPVOICE AI").resolve()
    if not bundle.exists():
        raise SystemExit(f"bundle not found: {bundle}")
    cli = cli_path(bundle)
    print(f"bundle : {bundle}")
    print(f"binary : {cli.name}\n")

    work = Path(tempfile.mkdtemp(prefix="topvoice_smoke_"))
    source = work / "source.wav"
    make_source(source)

    failures: list[str] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        print(f"  {'PASS' if ok else 'FAIL'}  {label}")
        if not ok:
            failures.append(label)
            if detail:
                print(f"        {detail.strip()[:400]}")

    # --- resources travel with the bundle -----------------------------
    result = run(cli, "--list-presets")
    check("shipped signatures are readable",
          "my_voice_signature" in result.stdout, result.stdout + result.stderr)

    result = run(cli, "--list-characters")
    check("shipped characters are readable",
          result.stdout.count("Hz") + result.stdout.count("نیم‌پرده") > 0
          and "telephone" in result.stdout, result.stdout + result.stderr)

    result = run(cli, "--list-platforms")
    check("delivery targets are readable",
          "LUFS" in result.stdout, result.stdout + result.stderr)

    # --- the audio path actually runs ---------------------------------
    mastered = work / "mastered.wav"
    result = run(cli, "-i", str(source), "-o", str(mastered), "-f", "wav",
                 "--platform", "Podcast (Apple)")
    check("masters a file", mastered.exists() and mastered.stat().st_size > 10000,
          result.stdout + result.stderr)

    # rubberband, the sub-boost chain and the limiter all live in here
    character = work / "character.wav"
    result = run(cli, "-i", str(source), "-o", str(character), "-f", "wav",
                 "--character", "deep_trailer")
    check("renders a character", character.exists() and character.stat().st_size > 10000,
          result.stdout + result.stderr)

    # --- analysis: librosa, numba and the JIT ------------------------
    # The one that failed. Nothing else in the bundle touches numba.
    result = run(cli, "-i", str(source), "--analyze")
    report = None
    if "{" in result.stdout:
        try:
            report = json.loads(result.stdout[result.stdout.index("{"):
                                              result.stdout.rindex("}") + 1])
        except ValueError:
            report = None
    check("analyses a file (librosa + numba)", report is not None,
          result.stdout + result.stderr)
    if report:
        f0 = report["pitch"]["f0_median_hz"]
        check(f"detected pitch is plausible ({f0:.1f} Hz)", 100.0 <= f0 <= 165.0)

    # --- builds a preset, which is a write to the user data directory --
    result = run(cli, "-i", str(source), "--make-preset", "smoke_test_profile",
                 "-o", str(work / "smoke.json"))
    check("writes a generated preset", (work / "smoke.json").exists(),
          result.stdout + result.stderr)

    print()
    if failures:
        print(f"{len(failures)} check(s) failed: {', '.join(failures)}")
        return 1
    print("bundle works: resources load, audio renders, analysis runs.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
