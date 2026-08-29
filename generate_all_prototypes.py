#!/usr/bin/env python3
"""
Render one source recording through every signature preset, side by side.

This is the audition tool used to pick a signature: it produces a matched-loudness
set so the presets can be compared without level differences colouring the choice.
It builds each chain from the preset JSON rather than from a copy of the filter
string, so what you hear here is exactly what the studio will render later.

ساخته شده توسط تیم اوراتوس
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from voice_signature_engine import (
    APP_NAME, CREDIT, DEFAULT_PRESET_DIR, OUTPUT_SAMPLE_RATE,
    TopVoiceError, VoiceProcessor, available_presets, ensure_ffmpeg,
    measure_loudness, probe_media,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=f"{APP_NAME} - render one recording through every signature",
        epilog=CREDIT,
    )
    parser.add_argument("input", help="مسیر فایل صوتی خام")
    parser.add_argument("-o", "--output-dir", default="prototypes", help="پوشه‌ی خروجی")
    parser.add_argument("--target-lufs", type=float, default=-16.0)
    parser.add_argument("--true-peak", type=float, default=-1.0)
    parser.add_argument("-p", "--presets", nargs="*", help="پریست‌های دلخواه (پیش‌فرض: همه)")
    args = parser.parse_args()

    try:
        ensure_ffmpeg()
    except TopVoiceError as exc:
        print(f"\n{exc}\n", file=sys.stderr)
        return 2

    source = Path(args.input).resolve()
    if not source.exists():
        print(f"فایل ورودی پیدا نشد: {source}", file=sys.stderr)
        return 1

    out_dir = Path(args.output_dir).resolve()
    out_dir.mkdir(parents=True, exist_ok=True)

    names = args.presets or available_presets()
    if not names:
        print(f"هیچ پریستی در {DEFAULT_PRESET_DIR} نیست.", file=sys.stderr)
        return 1

    results = {}
    for name in names:
        print(f"→ {name}")
        try:
            processor = VoiceProcessor(preset_path=name)
        except TopVoiceError as exc:
            print(f"   رد شد: {exc}", file=sys.stderr)
            continue
        for warning in processor.preset_warnings:
            print(f"   هشدار: {warning}", file=sys.stderr)

        target = out_dir / f"{source.stem}_{name}.wav"
        processor.process_file(
            input_path=str(source), output_path=str(target),
            target_lufs=args.target_lufs, target_tp=args.true_peak,
            output_format="both", verify_output=False,
        )
        measured = measure_loudness(target)
        info = probe_media(target)
        results[name] = {
            "wav": str(target),
            "mp3": str(target.with_suffix(".mp3")),
            "integrated_lufs": measured["integrated_lufs"],
            "true_peak_dbtp": measured["true_peak_dbtp"],
            "sample_rate": info["sample_rate"],
        }
        print(f"   {measured['integrated_lufs']:.1f} LUFS / "
              f"{measured['true_peak_dbtp']:.1f} dBTP / {info['sample_rate']} Hz")

    log_path = out_dir / "prototype_generation_log.json"
    log_path.write_text(json.dumps(results, indent=2, ensure_ascii=False), encoding="utf-8")

    print(f"\n{len(results)} نسخه ساخته شد در: {out_dir}")
    print("همه با بلندی یکسان مستر شده‌اند، پس تفاوتی که می‌شنوید فقط از خود امضاست.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
