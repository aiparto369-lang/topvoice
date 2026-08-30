#!/usr/bin/env python3
"""
================================================================================
 TOPVOICE AI - DSP & Mastering Engine
 Audio/video voice mastering, loudness compliance and batch automation.

 ساخته شده توسط تیم اوراتوس
================================================================================
"""
from __future__ import annotations

import os
import re
import sys
import json
import time
import uuid
import shutil
import logging
import tempfile
import argparse
import datetime
import threading
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, Iterable, List, Optional, Sequence, Tuple

# The daemon and CLI log in Persian. On Windows a redirected stdout defaults to
# cp1252, which raises UnicodeEncodeError on the first Persian character, so the
# streams are reconfigured before anything can write to them.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import numpy as np
import scipy.signal as signal
import soundfile as sf
import librosa

APP_NAME = "TOPVOICE AI"
APP_VERSION = "1.1.1"
CREDIT = "ساخته شده توسط تیم اوراتوس"

# Running from source and running from an installed bundle need different
# answers to "where do my files live". A bundle's own folder is read-only on
# both platforms once installed (Program Files, /Applications), so shipped
# presets are read from there while anything the user creates goes to their
# own data directory.
FROZEN = bool(getattr(sys, "frozen", False))
if FROZEN:
    BUNDLE_DIR = Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    SCRIPT_DIR = Path(sys.executable).parent
else:
    SCRIPT_DIR = Path(__file__).resolve().parent
    BUNDLE_DIR = SCRIPT_DIR


def _user_data_dir() -> Path:
    """Writable per-user location; the install directory may be read-only."""
    if sys.platform == "win32":
        base = os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local"
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support"
    else:
        base = os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share"
    target = Path(base) / "TopVoiceAI"
    try:
        target.mkdir(parents=True, exist_ok=True)
        return target
    except OSError:
        return SCRIPT_DIR


USER_DATA_DIR = _user_data_dir()

# Shipped presets are read-only; the wizard and the reference matcher write to
# the user copy, which takes precedence when both hold the same name.
DEFAULT_PRESET_DIR = BUNDLE_DIR / "presets"
USER_PRESET_DIR = USER_DATA_DIR / "presets"
CHARACTER_PRESET_DIR = DEFAULT_PRESET_DIR / "characters"
USER_CHARACTER_DIR = USER_PRESET_DIR / "characters"

# Working folders belong beside the app when run from source, and in the user's
# data directory once installed, where they are certain to be writable.
AUTO_PROCESS_DIR = (USER_DATA_DIR if FROZEN else SCRIPT_DIR) / "Auto_Process"

# The author's own frozen signature. This is a voice identity, not a setting, so
# nothing switches away from it on its own: platforms suggest a tone and say why,
# but applying that suggestion is always a deliberate act.
DEFAULT_SIGNATURE = "my_voice_signature"


def writable_preset_dir() -> Path:
    """Where a newly created preset should be written."""
    target = USER_PRESET_DIR if FROZEN else DEFAULT_PRESET_DIR
    target.mkdir(parents=True, exist_ok=True)
    return target

# loudnorm silently falls back to its dynamic mode whenever linear normalisation
# would overshoot the true-peak ceiling, and dynamic mode always emits 192 kHz.
# Every render re-pins the rate so delivery files stay at the intended rate.
OUTPUT_SAMPLE_RATE = 48000

# Rendering to 16-bit from a float chain without dither leaves quantisation
# distortion on quiet passages, which is exactly where spoken word lives.
DITHER_METHOD = "triangular"

# Sidechain ducking calibration. sidechaincompress reduces slightly more than the
# textbook (L-T)(1-1/R) because of its soft knee and RMS detector; these constants
# invert the measured response so the depth control reads in real decibels.
DUCK_HEADROOM_DB = 8.0
DUCK_CAL_SLOPE = 1.11
DUCK_CAL_OFFSET_DB = 1.0

VIDEO_EXTS = frozenset({".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"})
AUDIO_EXTS = frozenset({".wav", ".mp3", ".m4a", ".flac", ".aac", ".ogg", ".opus"})
MEDIA_EXTS = VIDEO_EXTS | AUDIO_EXTS

# WebM/Matroska reject AAC; muxing one produces an empty file and a late failure.
CONTAINER_AUDIO_CODEC: Dict[str, Tuple[str, str]] = {
    ".webm": ("libopus", "160k"),
    ".ogg": ("libopus", "160k"),
}
DEFAULT_VIDEO_AUDIO_CODEC = ("aac", "256k")

CONVERTER_CODECS: Dict[str, List[str]] = {
    "wav": ["-c:a", "pcm_s16le"],
    "mp3": ["-c:a", "libmp3lame"],
    "aac": ["-c:a", "aac"],
    "m4a": ["-c:a", "aac"],
    "flac": ["-c:a", "flac"],
    "opus": ["-c:a", "libopus"],
    "ogg": ["-c:a", "libvorbis"],
}

# Encoder bitrate ceilings. libopus and libvorbis refuse to open at all above
# these - a mono 320k request fails with a bare "Conversion failed!" - and the
# limit scales with channel count, so it is expressed per channel. libmp3lame's
# 320 is the format's own ceiling and does not scale.
CODEC_MAX_KBPS_PER_CHANNEL = {"aac": 256, "libopus": 256, "libvorbis": 192}
CODEC_MAX_KBPS_ABSOLUTE = {"libmp3lame": 320}


def clamp_bitrate(codec: str, bitrate: str, channels: int) -> str:
    """Reduce a requested bitrate to what `codec` will actually accept."""
    match = re.match(r"^\s*(\d+(?:\.\d+)?)\s*([kKmM]?)", str(bitrate))
    if not match:
        return str(bitrate)
    kbps = float(match.group(1))
    if match.group(2).lower() == "m":
        kbps *= 1000
    elif not match.group(2):
        kbps /= 1000.0                       # a raw bit-per-second figure

    ceiling = CODEC_MAX_KBPS_ABSOLUTE.get(codec)
    if ceiling is None and codec in CODEC_MAX_KBPS_PER_CHANNEL:
        ceiling = CODEC_MAX_KBPS_PER_CHANNEL[codec] * max(1, channels)
    if ceiling is not None and kbps > ceiling:
        log.info("%s cannot encode at %.0fk; using %dk", codec, kbps, ceiling)
        kbps = ceiling
    return f"{int(round(kbps))}k"


# Loudness measurement runs on an excerpt rather than the whole file: pitch and
# spectrum of a single speaker are stationary, so a couple of minutes carries the
# same information as an hour at a fraction of the time and memory.
ANALYSIS_EXCERPT_SECONDS = 120.0
PITCH_ANALYSIS_RATE = 16000

log = logging.getLogger("topvoice")


# =============================================================================
# Platform loudness targets
# =============================================================================
# =============================================================================
# Delivery targets
# =============================================================================
# Each entry carries the numbers that actually change the rendered file, plus
# where those numbers come from. The distinction matters: EBU R128 and Apple
# Podcasts publish their figures, while YouTube, Instagram and TikTok publish
# nothing and their targets are the community's measurement of what their
# playback normalisation does. Anything presented as a standard here is one.
#
#   target_lufs / mono_lufs  integrated loudness. Apple specifies 3 LU lower for
#                            mono because BS.1770 measures a mono file 3 LU
#                            quieter than the same content as dual mono.
#   target_tp                true-peak ceiling. Headroom for the lossy transcode
#                            every one of these platforms applies on upload.
#   target_lra               loudness range. NOT a platform specification - an
#                            engineering choice for the listening environment,
#                            labelled as such rather than dressed up as a spec.
#   normalises               whether the platform re-levels on playback. Where it
#                            does, delivering louder than target buys nothing:
#                            it is turned back down and the dynamics are gone.
#   signature                the tonal profile suited to how this platform is
#                            listened to. Offered, never imposed: DEFAULT_SIGNATURE
#                            stays selected until someone asks for the suggestion,
#                            because loudness is a delivery requirement while tone
#                            is the author's identity. Every reason below is backed
#                            by the measured response of the preset, not adjectives.
PLATFORM_PRESETS: Dict[str, Dict[str, Any]] = {
    "Educational Video / Courses": {
        "signature": "signature_a_natural_authority",
        "signature_reason": "بیشترین تفکیک کلمات با تُن طبیعی: ‎+۲٫۵ dB وضوح نسبت به گرما، کمپرسور ملایم ۲٫۲:۱ برای گوش دادن طولانی",
        "target_lufs": -16.0, "mono_lufs": -19.0, "target_tp": -1.5, "target_lra": 7.0,
        "normalises": False,
        "authority": "engineering",
        "source": "بدون استاندارد منتشرشده؛ هم‌تراز با توصیه‌ی پادکست اپل",
        "desc": "برای پخش در محیط مطالعه و هدفون. دامنه‌ی فشرده تا صدا در بخش‌های آرام گم نشود.",
    },
    "YouTube": {
        "signature": "signature_a_natural_authority",
        "signature_reason": "متعادل برای هدفون و اسپیکر لپ‌تاپ؛ پردازش کمتر از B، وضوح بیشتر از C",
        "target_lufs": -14.0, "mono_lufs": -17.0, "target_tp": -1.0, "target_lra": 9.0,
        "normalises": True,
        "authority": "measured",
        "source": "یوتیوب مشخصاتی منتشر نمی‌کند؛ رفتار اندازه‌گیری‌شده حدود ‎−۱۴ LUFS",
        "desc": "بلندتر از این هدف سودی ندارد: یوتیوب پایین می‌آوردش و دینامیک از دست رفته باقی می‌ماند.",
    },
    "Instagram / Reels / TikTok": {
        "signature": "signature_b_modern_presence",
        "signature_reason": "روشن‌ترین و کم‌بم‌ترین امضا (‎−۰٫۴ dB گرما): اسپیکر موبایل زیر ۵۰۰ هرتز را پخش نمی‌کند و کمپرسور سریع ۲٫۸:۱ در محیط پرسروصدا دوام می‌آورد",
        "target_lufs": -14.0, "mono_lufs": -17.0, "target_tp": -1.5, "target_lra": 6.0,
        "normalises": True,
        "authority": "measured",
        "source": "بدون مشخصات منتشرشده؛ رفتار اندازه‌گیری‌شده حدود ‎−۱۴ LUFS",
        "desc": "تنگ‌ترین دامنه‌ی دینامیک، چون شنونده در محیط پرسروصدا و با اسپیکر موبایل گوش می‌دهد.",
    },
    "Podcast (Apple)": {
        "signature": "my_voice_signature",
        "signature_reason": "گرم‌ترین تُن (‎+۱٫۸ dB) و ملایم‌ترین کمپرسور (۱٫۷:۱ با اتک ۳۵ms) برای کمترین خستگی شنیداری در محتوای بلند",
        "target_lufs": -16.0, "mono_lufs": -19.0, "target_tp": -1.0, "target_lra": 8.0,
        "normalises": False,
        "authority": "published",
        "source": "مشخصات منتشرشده‌ی Apple Podcasts: ‎−۱۶ LUFS استریو، ‎−۱۹ LUFS مونو، ‎−۱ dBTP",
        "desc": "استاندارد منتشرشده. هدف مونو ۳ واحد پایین‌تر است و خودکار اعمال می‌شود.",
    },
    "Aparat / Telegram": {
        "signature": "signature_b_modern_presence",
        "signature_reason": "مصرف عمدتاً موبایلی؛ همان دلیل اینستاگرام",
        "target_lufs": -16.0, "mono_lufs": -19.0, "target_tp": -1.0, "target_lra": 8.0,
        "normalises": False,
        "authority": "engineering",
        "source": "هیچ‌کدام نرمال‌سازی نمی‌کنند و مشخصاتی منتشر نکرده‌اند",
        "desc": "فایل دقیقاً با همین بلندی پخش می‌شود، چون این‌ها سطح را دست نمی‌زنند.",
    },
    "EBU R128 Broadcast": {
        "signature": "signature_a_natural_authority",
        "signature_reason": "برودکست تُن طبیعی می‌خواهد نه هایپ‌شده؛ A کم‌پردازش‌ترین گزینه‌ی واضح است",
        "target_lufs": -23.0, "mono_lufs": -23.0, "target_tp": -1.0, "target_lra": 15.0,
        "normalises": False,
        "authority": "published",
        "source": "استاندارد EBU R128: ‎−۲۳٫۰ LUFS با رواداری ‎±۰٫۵ و حداکثر ‎−۱ dBTP",
        "desc": "استاندارد رسمی برودکست. دامنه‌ی دینامیک بازتر چون محیط پخش کنترل‌شده است.",
    },
}


def platform_target(spec: Dict[str, Any], channels: int) -> float:
    """
    Integrated loudness target for a source with this many channels.

    BS.1770 measures a mono file about 3 LU quieter than the same programme
    carried as dual mono, so a single figure cannot serve both. Apple publishes
    the pair; the others are shifted by the same 3 LU for consistency.
    """
    if channels == 1 and spec.get("mono_lufs") is not None:
        return float(spec["mono_lufs"])
    return float(spec["target_lufs"])


# =============================================================================
# Errors
# =============================================================================
class TopVoiceError(Exception):
    """Base class for every failure this engine reports to a user."""


class FFmpegMissingError(TopVoiceError):
    pass


class FFmpegError(TopVoiceError):
    """Carries the line of ffmpeg stderr that actually explains the failure."""

    def __init__(self, message: str, stderr: str = "", cmd: Optional[Sequence[str]] = None):
        super().__init__(message)
        self.stderr = stderr
        self.cmd = list(cmd) if cmd else []


class CancelledError(TopVoiceError):
    pass


class PresetNotFoundError(TopVoiceError):
    pass


# =============================================================================
# FFmpeg plumbing
# =============================================================================
_FFMPEG_CHECKED: Dict[str, str] = {}

_NOISE_PREFIXES = (
    "ffmpeg version", "built with", "configuration:", "lib", "Input #", "Output #",
    "Stream mapping", "Metadata:", "Duration:", "Press [q]", "frame=", "size=",
    "video:", "encoder", "  ", "[out#", "[in#",
)


def ensure_ffmpeg() -> Tuple[str, str]:
    """Locate ffmpeg/ffprobe once, with an actionable message when missing."""
    if _FFMPEG_CHECKED:
        return _FFMPEG_CHECKED["ffmpeg"], _FFMPEG_CHECKED["ffprobe"]

    ffmpeg = shutil.which("ffmpeg")
    ffprobe = shutil.which("ffprobe")
    if not ffmpeg or not ffprobe:
        if sys.platform == "win32":
            how = "winget install Gyan.FFmpeg   یا از https://ffmpeg.org/download.html دانلود کنید"
        elif sys.platform == "darwin":
            how = "brew install ffmpeg"
        else:
            how = "sudo apt install ffmpeg"
        raise FFmpegMissingError(
            "FFmpeg روی این سیستم پیدا نشد و بدون آن هیچ پردازشی ممکن نیست.\n"
            f"روش نصب: {how}\n"
            "پس از نصب، پنجره‌ی ترمینال را ببندید و برنامه را دوباره اجرا کنید."
        )
    _FFMPEG_CHECKED["ffmpeg"] = ffmpeg
    _FFMPEG_CHECKED["ffprobe"] = ffprobe
    return ffmpeg, ffprobe


_FILTERS_AVAILABLE: Optional[frozenset] = None


def available_filters() -> frozenset:
    """The filter names this FFmpeg build actually carries.

    Not every build carries every filter. `rubberband` in particular is an
    optional external library: the full Gyan build that `winget install
    Gyan.FFmpeg` delivers has it, while Homebrew's formula and Chocolatey's
    `ffmpeg` package do not. Nine of the shipped characters transpose pitch,
    so assuming it is present means those characters fail for every macOS user
    who followed this project's own install instructions. Probed once and
    cached.
    """
    global _FILTERS_AVAILABLE
    if _FILTERS_AVAILABLE is None:
        names = set()
        try:
            ffmpeg, _ = ensure_ffmpeg()
            listing = subprocess.run(
                [ffmpeg, "-hide_banner", "-filters"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=30).stdout
            for line in listing.splitlines():
                # "  T.. acompressor   A->A   Audio compressor."
                # The width of the flag column is not stable across releases -
                # FFmpeg 8 prints two characters where earlier builds printed
                # three - so anchor on the "in->out" column, which is not.
                fields = line.split()
                if len(fields) >= 3 and "->" in fields[2]:
                    names.add(fields[1])
        except (OSError, subprocess.SubprocessError, FFmpegMissingError):
            # Building a filtergraph used to need nothing but the spec, and it
            # should stay that way: a missing FFmpeg has to surface at render
            # time with its install instructions, not here. An empty set means
            # "assume nothing", which selects the chain that works everywhere.
            pass
        # Reproducing "it works here but not on their machine" needs a way to
        # pretend a filter is missing. Homebrew's FFmpeg and Chocolatey's
        # `ffmpeg` package both ship without rubberband, so this is the
        # difference that actually comes up in support.
        hidden = {n.strip() for n in
                  os.environ.get("TOPVOICE_DISABLE_FILTERS", "").split(",")
                  if n.strip()}
        _FILTERS_AVAILABLE = frozenset(names - hidden)
    return _FILTERS_AVAILABLE


def has_filter(name: str) -> bool:
    """False only when the probe succeeded and the filter was absent."""
    filters = available_filters()
    return bool(filters) and name in filters


def graph_filters(graph: str) -> List[str]:
    """The filter names a filtergraph string invokes, in order."""
    return re.findall(r"(?:^|,)\s*([a-z0-9_]+)=", graph or "")


def missing_filters(graph: str) -> List[str]:
    """Which of a graph's filters this build does not carry.

    Empty when the probe could not run, so a machine we cannot interrogate is
    never accused of missing something.
    """
    known = available_filters()
    if not known:
        return []
    return sorted({f for f in graph_filters(graph) if f not in known})


def require_filters(graph: str, what: str) -> None:
    """Refuse a graph this FFmpeg cannot run, and say which filter is missing.

    FFmpeg answers a filtergraph it cannot build with "No such filter" and an
    exit code, which reaches the person as a failed job and nothing else. The
    characters between them need sixteen filters; a build missing any one of
    them breaks a specific set of characters for a reason that is invisible
    from the outside. Naming it costs one cached probe.
    """
    absent = missing_filters(graph)
    if absent:
        raise TopVoiceError(
            "این نسخه‌ی FFmpeg فیلترهای لازم برای «%s» را ندارد: %s\n"
            "نسخه‌ی کامل FFmpeg را نصب کنید، یا کاراکتر دیگری انتخاب کنید."
            % (what, "، ".join(absent)))


_ENCODERS_AVAILABLE: Optional[frozenset] = None


def available_encoders() -> frozenset:
    """The encoder names this build carries.

    Several of the offered output formats need an external encoder that not
    every build has - `ogg` needs libvorbis, `mp3` needs libmp3lame - and when
    one is absent FFmpeg says only "Conversion failed!", which tells the person
    holding the file nothing.
    """
    global _ENCODERS_AVAILABLE
    if _ENCODERS_AVAILABLE is None:
        names = set()
        try:
            ffmpeg, _ = ensure_ffmpeg()
            listing = subprocess.run(
                [ffmpeg, "-hide_banner", "-encoders"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=30).stdout
            for line in listing.splitlines():
                fields = line.split()
                # " A....D libvorbis   libvorbis (codec vorbis)"
                if len(fields) >= 2 and len(fields[0]) == 6 and fields[0][0] in "AVSD":
                    names.add(fields[1])
        except (OSError, subprocess.SubprocessError, FFmpegMissingError):
            pass
        hidden = {n.strip() for n in
                  os.environ.get("TOPVOICE_DISABLE_ENCODERS", "").split(",")
                  if n.strip()}
        _ENCODERS_AVAILABLE = frozenset(names - hidden)
    return _ENCODERS_AVAILABLE


def require_encoder(fmt: str, codec: str) -> None:
    """Fail with the format's name rather than with FFmpeg's exit code.

    Substituting a different encoder would hand back a file that is not the
    format that was asked for, so this reports instead of guessing.
    """
    encoders = available_encoders()
    if encoders and codec not in encoders:
        raise TopVoiceError(
            f"این نسخه‌ی FFmpeg رمزگذار «{codec}» را ندارد، پس خروجی "
            f"{fmt.upper()} ساخته نمی‌شود.\n"
            "یک فرمت دیگر انتخاب کنید (WAV و FLAC همیشه در دسترس‌اند) یا "
            "نسخه‌ی کامل FFmpeg را نصب کنید.")


# Preferred order for the converter's menu; MP3 first because it is what most
# people are asked for.
FORMAT_ORDER = ("mp3", "wav", "m4a", "flac", "opus", "ogg")


def writable_formats() -> List[str]:
    """The output formats this build can actually produce, upper-cased.

    Showing a format the build cannot write only moves the failure from the
    menu to the moment the person presses the button.
    """
    encoders = available_encoders()
    out = []
    for fmt in FORMAT_ORDER:
        args = CONVERTER_CODECS.get(fmt)
        if not args:
            continue
        codec = args[args.index("-c:a") + 1]
        if not encoders or codec in encoders:
            out.append(fmt.upper())
    return out or ["WAV"]


_SOXR_AVAILABLE: Optional[bool] = None


def has_soxr() -> bool:
    """Whether this build can actually resample through libsoxr.

    soxr is the better resampler and it is what this project asks for, but it
    is another optional library rather than part of FFmpeg proper - Homebrew's
    formula does not include it. Asking for it on a build without it does not
    quietly degrade, it fails the render outright, and resampling sits on the
    main mastering path rather than off to one side.

    Probed by doing it: the configuration string can be parsed, but running
    the operation is the question actually being asked.
    """
    global _SOXR_AVAILABLE
    if _SOXR_AVAILABLE is None:
        _SOXR_AVAILABLE = False
        try:
            ffmpeg, _ = ensure_ffmpeg()
            probe = subprocess.run(
                [ffmpeg, "-v", "error", "-f", "lavfi", "-i", "anullsrc=r=44100",
                 "-af", "aresample=48000:resampler=soxr", "-t", "0.05",
                 "-f", "null", "-"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=30)
            _SOXR_AVAILABLE = probe.returncode == 0
            if not _SOXR_AVAILABLE:
                log.info("FFmpeg has no libsoxr; using the built-in resampler")
        except (OSError, subprocess.SubprocessError, FFmpegMissingError):
            pass
        if os.environ.get("TOPVOICE_DISABLE_SOXR"):
            _SOXR_AVAILABLE = False
    return _SOXR_AVAILABLE


def resample_filter(rate: int = None, dither: str = None) -> str:
    """`aresample` spelled the best way this build supports."""
    parts = [f"aresample={rate or OUTPUT_SAMPLE_RATE}"]
    if has_soxr():
        parts.append("resampler=soxr")
    if dither:
        parts.append(f"dither_method={dither}")
    return ":".join(parts)


def _meaningful_error(stderr: str) -> str:
    """Pull the explanatory line out of ffmpeg stderr instead of an exit code."""
    lines = [ln.strip() for ln in (stderr or "").splitlines() if ln.strip()]
    for line in reversed(lines):
        if line.startswith(_NOISE_PREFIXES):
            continue
        if re.match(r"^\[?(Parsed_|libav|swscaler)", line):
            continue
        return line
    return lines[-1] if lines else "ffmpeg بدون پیام خطا شکست خورد."


def run_ffmpeg(
    args: Sequence[str],
    total_seconds: Optional[float] = None,
    on_progress: Optional[Callable[[float], None]] = None,
    cancel: Optional[threading.Event] = None,
) -> str:
    """
    Run ffmpeg and return its stderr.

    Always passes -nostdin: without it a backgrounded render competes with the
    parent for console input. Raises FFmpegError carrying the real reason.
    """
    ffmpeg, _ = ensure_ffmpeg()
    cmd = [ffmpeg, "-hide_banner", "-nostdin", "-y", *args]
    want_progress = on_progress is not None and total_seconds and total_seconds > 0
    if want_progress:
        cmd += ["-progress", "pipe:1", "-nostats"]

    log.debug("ffmpeg %s", " ".join(cmd[1:]))
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        errors="replace",
    )

    err_chunks: List[str] = []

    def _drain_stderr() -> None:
        assert proc.stderr is not None
        for line in proc.stderr:
            err_chunks.append(line)

    err_thread = threading.Thread(target=_drain_stderr, daemon=True)
    err_thread.start()

    cancelled = False
    try:
        assert proc.stdout is not None
        for line in proc.stdout:
            if cancel is not None and cancel.is_set():
                cancelled = True
                proc.terminate()
                break
            if want_progress and line.startswith("out_time_us="):
                raw = line.split("=", 1)[1].strip()
                if raw.isdigit():
                    on_progress(min(1.0, int(raw) / 1e6 / total_seconds))
        if cancel is not None and cancel.is_set() and not cancelled:
            cancelled = True
            proc.terminate()
        proc.wait(timeout=20)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()
    finally:
        err_thread.join(timeout=5)
        for stream in (proc.stdout, proc.stderr):
            try:
                if stream:
                    stream.close()
            except Exception:
                pass

    stderr = "".join(err_chunks)
    if cancelled:
        raise CancelledError("پردازش توسط کاربر لغو شد.")
    if proc.returncode != 0:
        raise FFmpegError(_meaningful_error(stderr), stderr=stderr, cmd=cmd)
    return stderr


def probe_media(path: Path) -> Dict[str, Any]:
    """Container facts needed before deciding how to process a file."""
    _, ffprobe = ensure_ffmpeg()
    cmd = [
        ffprobe, "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    res = subprocess.run(cmd, capture_output=True, text=True,
                         encoding="utf-8", errors="replace", stdin=subprocess.DEVNULL)
    if res.returncode != 0:
        raise FFmpegError(_meaningful_error(res.stderr), stderr=res.stderr, cmd=cmd)

    data = json.loads(res.stdout or "{}")
    streams = data.get("streams", [])
    audio = [s for s in streams if s.get("codec_type") == "audio"]
    video = [s for s in streams if s.get("codec_type") == "video"]

    duration = 0.0
    for candidate in (data.get("format", {}).get("duration"), *(s.get("duration") for s in streams)):
        try:
            duration = max(duration, float(candidate))
        except (TypeError, ValueError):
            continue

    first_audio = audio[0] if audio else {}
    return {
        "duration": duration,
        "has_audio": bool(audio),
        "has_video": bool(video),
        "audio_streams": len(audio),
        "sample_rate": int(first_audio.get("sample_rate", 0) or 0),
        "channels": int(first_audio.get("channels", 0) or 0),
        "audio_codec": first_audio.get("codec_name", ""),
        "video_codec": (video[0].get("codec_name", "") if video else ""),
    }


_LOUDNESS_PATTERNS = {
    "integrated_lufs": re.compile(r"^\s*I:\s*(-?[\d.]+)\s*LUFS"),
    "loudness_range": re.compile(r"^\s*LRA:\s*(-?[\d.]+)\s*LU"),
    "true_peak_dbtp": re.compile(r"^\s*Peak:\s*(-?[\d.]+)\s*dBFS"),
    "threshold_lufs": re.compile(r"^\s*Threshold:\s*(-?[\d.]+)\s*LUFS"),
}


def measure_loudness(path: Path) -> Dict[str, float]:
    """
    EBU R128 measurement of a rendered file.

    Parses only the trailing Summary block, so the per-frame progress lines
    cannot be mistaken for results, and reports missing values as an error
    rather than substituting a plausible-looking default.
    """
    stderr = run_ffmpeg(["-i", str(path), "-af", "ebur128=peak=true", "-f", "null", "-"])
    tail = stderr.split("Summary:")[-1] if "Summary:" in stderr else ""
    out: Dict[str, float] = {}
    for line in tail.splitlines():
        for key, pattern in _LOUDNESS_PATTERNS.items():
            if key in out:
                continue
            m = pattern.match(line)
            if m:
                out[key] = float(m.group(1))
    missing = {"integrated_lufs", "true_peak_dbtp"} - out.keys()
    if missing:
        raise FFmpegError(f"اندازه‌گیری بلندی ناموفق بود (مقادیر یافت‌نشده: {sorted(missing)}).", stderr=stderr)
    return out


def _dur_arg(seconds: float) -> str:
    return f"{max(0.0, seconds):.3f}"


# =============================================================================
# Analysis
# =============================================================================
class VoiceAnalyzer:
    """Acoustic, spectral and dynamic profiling of a speaker recording."""

    @staticmethod
    def _excerpt_to_wav(src: Path, dst: Path, duration: float) -> float:
        """Mono 48 kHz excerpt from the middle, where the speaker is settled."""
        take = min(ANALYSIS_EXCERPT_SECONDS, duration) if duration > 0 else ANALYSIS_EXCERPT_SECONDS
        start = max(0.0, (duration - take) / 2.0) if duration > take else 0.0
        args = ["-ss", _dur_arg(start), "-i", str(src), "-t", _dur_arg(take),
                "-vn", "-map", "0:a:0", "-ac", "1", "-ar", str(OUTPUT_SAMPLE_RATE),
                "-c:a", "pcm_f32le", str(dst)]
        run_ffmpeg(args)
        return take

    @staticmethod
    def analyze_audio(file_path: str, excerpt_seconds: Optional[float] = None) -> Dict[str, Any]:
        path_obj = Path(file_path).resolve()
        if not path_obj.exists():
            raise FileNotFoundError(f"فایل پیدا نشد: {path_obj}")

        info = probe_media(path_obj)
        if not info["has_audio"]:
            raise TopVoiceError(f"این فایل هیچ تراک صوتی ندارد: {path_obj.name}")

        global ANALYSIS_EXCERPT_SECONDS
        take_limit = excerpt_seconds if excerpt_seconds else ANALYSIS_EXCERPT_SECONDS

        tmp = Path(tempfile.gettempdir()) / f"topvoice_an_{uuid.uuid4().hex[:8]}.wav"
        try:
            duration = info["duration"]
            take = min(take_limit, duration) if duration > 0 else take_limit
            start = max(0.0, (duration - take) / 2.0) if duration > take else 0.0
            run_ffmpeg(["-ss", _dur_arg(start), "-i", str(path_obj), "-t", _dur_arg(take),
                        "-vn", "-map", "0:a:0", "-ac", "1", "-ar", str(OUTPUT_SAMPLE_RATE),
                        "-c:a", "pcm_f32le", str(tmp)])

            mono, sr = sf.read(str(tmp), dtype="float32", always_2d=False)
            if mono.ndim == 2:                      # defensive: -ac 1 should prevent this
                mono = mono.mean(axis=1)
            if mono.size == 0:
                raise TopVoiceError("نمونه‌ی صوتی برای تحلیل خالی است.")

            # --- dynamics -------------------------------------------------
            peak_val = float(np.max(np.abs(mono)))
            peak_db = float(20 * np.log10(peak_val + 1e-12))
            rms_val = float(np.sqrt(np.mean(mono ** 2)))
            rms_db = float(20 * np.log10(rms_val + 1e-12))
            dc_offset = float(np.mean(mono))

            # --- pitch ----------------------------------------------------
            # YIN cost scales with sample rate, and its default 2048-sample frame
            # cannot even resolve fmin=55 Hz above ~112 kHz. Speech F0 lives well
            # under 400 Hz, so the analysis runs decimated.
            pitch_sig = librosa.resample(mono, orig_sr=sr, target_sr=PITCH_ANALYSIS_RATE)
            f0 = librosa.yin(pitch_sig, fmin=55, fmax=400, sr=PITCH_ANALYSIS_RATE, frame_length=1024)
            f0_clean = f0[np.isfinite(f0)]
            f0_clean = f0_clean[(f0_clean >= 55) & (f0_clean <= 400)]
            has_pitch = f0_clean.size > 0
            f0_median = float(np.median(f0_clean)) if has_pitch else 0.0
            f0_mean = float(np.mean(f0_clean)) if has_pitch else 0.0
            f0_std = float(np.std(f0_clean)) if has_pitch else 0.0

            # --- spectrum -------------------------------------------------
            nperseg = int(min(8192, max(256, 2 ** int(np.floor(np.log2(max(256, mono.size)))))))
            freqs, psd = signal.welch(mono, sr, nperseg=nperseg)
            total_power = float(np.sum(psd)) + 1e-12

            def band_pct(f_low: float, f_high: float) -> float:
                idx = (freqs >= f_low) & (freqs < f_high)
                return float(np.sum(psd[idx]) / total_power * 100.0)

            low_mids_pct = band_pct(250, 600)

            valid = (freqs >= 100) & (freqs <= min(7500, sr / 2 - 1))
            if np.count_nonzero(valid) >= 8:
                slope = float(np.polyfit(np.log10(freqs[valid]), 10 * np.log10(psd[valid] + 1e-12), 1)[0])
                tilt_db_oct = slope * float(np.log10(2))
            else:
                tilt_db_oct = 0.0

            loud = measure_loudness(tmp)

            return {
                "file_info": {
                    "path": str(path_obj),
                    "sample_rate": info["sample_rate"] or sr,
                    "channels": info["channels"],
                    "duration_seconds": round(duration, 2),
                    "analysed_seconds": round(float(mono.size) / sr, 2),
                    "audio_codec": info["audio_codec"],
                },
                "dynamics": {
                    "peak_dbfs": round(peak_db, 2),
                    "rms_dbfs": round(rms_db, 2),
                    "crest_factor_db": round(peak_db - rms_db, 2),
                    "integrated_lufs": round(loud["integrated_lufs"], 2),
                    "loudness_range_lra": round(loud.get("loudness_range", 0.0), 2),
                    "true_peak_dbtp": round(loud["true_peak_dbtp"], 2),
                    "dc_offset": dc_offset,
                },
                "pitch": {
                    "f0_median_hz": round(f0_median, 2),
                    "f0_mean_hz": round(f0_mean, 2),
                    "f0_std_hz": round(f0_std, 2),
                    "voiced_detected": bool(has_pitch),
                },
                "spectral_distribution_pct": {
                    "sub_bass_0_80hz": round(band_pct(0, 80), 4),
                    "warmth_f0_80_250hz": round(band_pct(80, 250), 2),
                    "boxiness_lowmids_250_600hz": round(low_mids_pct, 2),
                    "core_midrange_600_1500hz": round(band_pct(600, 1500), 2),
                    "presence_1500_4000hz": round(band_pct(1500, 4000), 2),
                    "sibilance_4000_8000hz": round(band_pct(4000, 8000), 2),
                    "air_above_8000hz": round(band_pct(8000, sr / 2), 4),
                },
                "acoustics": {
                    "spectral_tilt_db_octave": round(tilt_db_oct, 2),
                    "room_boxiness_present": bool(low_mids_pct > 15.0),
                },
            }
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    log.debug("could not remove temp analysis file %s", tmp)

    @staticmethod
    def build_preset_from_analysis(report: Dict[str, Any], profile_name: str) -> Dict[str, Any]:
        """Turn an analysis report into a usable starting signature."""
        pitch = report["pitch"]
        spec = report["spectral_distribution_pct"]
        f0 = pitch["f0_median_hz"] or 120.0

        boxiness = spec["boxiness_lowmids_250_600hz"]
        debox_gain = -round(min(4.0, max(1.0, (boxiness - 10.0) * 0.35)), 1)
        sibilance = spec["sibilance_4000_8000hz"]
        deesser = round(min(0.6, max(0.25, 0.25 + sibilance * 0.02)), 2)

        return {
            "profile_name": profile_name,
            "version": "1.0.0",
            "author": f"{APP_NAME} Calibration Wizard",
            "description": f"پروفایل خودکار از تحلیل صدا (F0 = {f0:.0f} Hz)",
            "adaptive_layer": {
                "highpass_freq_hz": round(max(50.0, f0 * 0.45), 1),
                "highpass_poles": 2,
                "debox_freq_hz": 380.0,
                "debox_gain_db": debox_gain,
                "debox_q": 1.1,
                "nasal_smooth_freq_hz": 820.0,
                "nasal_smooth_gain_db": -1.0,
                "nasal_smooth_q": 1.8,
                "deesser_intensity": deesser,
                "deesser_max_attenuation": 0.5,
                "deesser_frequency": 0.5,
            },
            "voice_identity_layer": {
                "warmth_f0_freq_hz": round(f0, 1),
                "warmth_f0_gain_db": 1.8,
                "warmth_f0_q": 0.9,
                "presence_formant3_freq_hz": 2400.0,
                "presence_formant3_gain_db": 2.2,
                "presence_formant3_q": 1.1,
                "presence_formant4_freq_hz": 4500.0,
                "presence_formant4_gain_db": 1.8,
                "presence_formant4_q": 0.8,
                "compression": {
                    "threshold_db": -20.0, "ratio": 2.2, "attack_ms": 25,
                    "release_ms": 120, "makeup_db": 2.0, "knee_db": 6.0,
                },
            },
            "master_layer": {
                "default_target_lufs": -16.0,
                "default_true_peak_dbtp": -1.0,
                "loudness_range_lra": 7.0,
            },
            "created_at": datetime.date.today().isoformat(),
        }


# =============================================================================
# Filtergraph
# =============================================================================
class FiltergraphBuilder:
    """Builds the mastering chain, with the preset validated before use."""

    PRESENCE_MIN_HZ = 1000.0

    @staticmethod
    def validate_preset(preset: Dict[str, Any]) -> List[str]:
        """
        Report values that are internally inconsistent.

        This is advisory, never fatal: a preset is an artistic object and the
        engine must not silently retune someone's signature. It exists because a
        'presence' band parked at 220 Hz reads as a typo but renders as a bass
        boost, and nothing else in the pipeline would ever mention it.
        """
        warnings: List[str] = []
        ident = preset.get("voice_identity_layer", {})
        for key in ("presence_formant3", "presence_formant4"):
            freq = ident.get(f"{key}_freq_hz")
            if freq is not None and float(freq) < FiltergraphBuilder.PRESENCE_MIN_HZ:
                warnings.append(
                    f"{key}_freq_hz = {freq} Hz در باند حضور نیست (زیر "
                    f"{FiltergraphBuilder.PRESENCE_MIN_HZ:.0f} هرتز). این مقدار "
                    "گرمای بم اضافه می‌کند، نه وضوح کلمات."
                )
        comp = ident.get("compression", {})
        if float(comp.get("ratio", 1.0)) < 1.0:
            warnings.append("compression.ratio کمتر از ۱ است و صدا را منبسط می‌کند.")
        adapt = preset.get("adaptive_layer", {})
        if float(adapt.get("highpass_freq_hz", 0)) > float(ident.get("warmth_f0_freq_hz", 1e9)):
            warnings.append("فرکانس highpass بالاتر از فرکانس پایه است و گرما را حذف می‌کند.")
        return warnings

    @staticmethod
    def build_filtergraph(
        preset_dict: Dict[str, Any],
        remove_silence: bool = False,
        silence_duration: float = 0.8,
        silence_threshold: float = -38.0,
        denoise: bool = False,
    ) -> str:
        adapt = preset_dict.get("adaptive_layer", {})
        ident = preset_dict.get("voice_identity_layer", {})
        comp = ident.get("compression", {})
        filters: List[str] = [resample_filter()]

        # Broadband noise has to come off before the compressor, or the
        # compressor's make-up gain lifts the room tone back up with the voice.
        if denoise:
            filters.append("afftdn=nr=12:nf=-45:tn=1")

        hp_f = float(adapt.get("highpass_freq_hz", 55.0))
        hp_p = int(adapt.get("highpass_poles", 2))
        filters.append(f"highpass=f={hp_f:.1f}:p={hp_p}")

        def peaking(freq_key: str, q_key: str, gain_key: str, source: Dict[str, Any]) -> None:
            if freq_key not in source:
                return
            filters.append(
                f"equalizer=f={float(source[freq_key]):.1f}:t=q:"
                f"w={float(source[q_key]):.2f}:g={float(source[gain_key]):.2f}"
            )

        peaking("debox_freq_hz", "debox_q", "debox_gain_db", adapt)
        peaking("nasal_smooth_freq_hz", "nasal_smooth_q", "nasal_smooth_gain_db", adapt)
        peaking("warmth_f0_freq_hz", "warmth_f0_q", "warmth_f0_gain_db", ident)
        peaking("presence_formant3_freq_hz", "presence_formant3_q", "presence_formant3_gain_db", ident)
        peaking("presence_formant4_freq_hz", "presence_formant4_q", "presence_formant4_gain_db", ident)

        # A match layer is a free-form band list derived from a reference
        # recording rather than authored by hand, so it is emitted after the
        # fixed identity slots and before the dynamics.
        for band in preset_dict.get("match_layer") or []:
            filters.append(
                f"equalizer=f={float(band['freq']):.1f}:t=q:"
                f"w={float(band['q']):.2f}:g={float(band['gain']):.2f}")

        de_i = float(adapt.get("deesser_intensity", 0.35))
        de_m = float(adapt.get("deesser_max_attenuation", 0.5))
        de_f = float(adapt.get("deesser_frequency", 0.5))
        filters.append(f"deesser=i={de_i:.2f}:m={de_m:.2f}:f={de_f:.2f}:s=o")

        filters.append(
            "acompressor="
            f"threshold={float(comp.get('threshold_db', -17.0)):.1f}dB:"
            f"ratio={float(comp.get('ratio', 1.7)):.2f}:"
            f"attack={float(comp.get('attack_ms', 35.0)):.1f}:"
            f"release={float(comp.get('release_ms', 180.0)):.1f}:"
            f"makeup={float(comp.get('makeup_db', 1.5)):.1f}dB:"
            f"knee={float(comp.get('knee_db', 8.0)):.1f}dB"
        )

        if remove_silence:
            filters.append(
                f"silenceremove=stop_periods=-1:stop_duration={silence_duration:.2f}:"
                f"stop_threshold={silence_threshold:.1f}dB"
            )
        return ",".join(filters)


# =============================================================================
# Reference tonal matching
# =============================================================================
class ReferenceMatcher:
    """
    Move a recording toward the tonal balance of a reference.

    This matches *timbre*, not identity. It measures how a reference distributes
    energy across the spectrum and builds an EQ curve that nudges your own voice
    toward the same distribution - the technique a mastering engineer uses to sit
    a mix in the same space as a commercial release. What it cannot do, and does
    not claim to do, is make one person sound like another: who a voice belongs
    to is carried by vocal-tract shape, phonetics and prosody, none of which is a
    filter curve.

    The curve is deliberately coarse and clamped. Half-octave bands cannot chase
    the fine structure of an individual utterance, which is exactly what should
    not be copied, and the per-band limit keeps a wildly different reference from
    destroying the source instead of colouring it.
    """

    # Half-octave centres across the range that carries speech character.
    BANDS = (100.0, 140.0, 200.0, 280.0, 400.0, 560.0, 800.0, 1120.0,
             1600.0, 2240.0, 3150.0, 4500.0, 6300.0, 9000.0)
    BAND_Q = 1.6
    ANALYSIS_SECONDS = 120.0

    @staticmethod
    def spectrum(path: Path, seconds: Optional[float] = None) -> "np.ndarray":
        """Per-band level in dB, with the overall level removed.

        Only the shape matters here; absolute loudness is the job of the
        normalisation stage, so the curve is mean-subtracted to keep the two
        concerns from fighting each other.
        """
        info = probe_media(Path(path))
        if not info["has_audio"]:
            raise TopVoiceError(f"این فایل هیچ تراک صوتی ندارد: {Path(path).name}")

        take = min(seconds or ReferenceMatcher.ANALYSIS_SECONDS, info["duration"] or 1e9)
        start = max(0.0, (info["duration"] - take) / 2.0) if info["duration"] > take else 0.0
        tmp = Path(tempfile.gettempdir()) / f"topvoice_ref_{uuid.uuid4().hex[:8]}.wav"
        try:
            run_ffmpeg(["-ss", _dur_arg(start), "-i", str(path), "-t", _dur_arg(take),
                        "-vn", "-map", "0:a:0", "-ac", "1", "-ar", str(OUTPUT_SAMPLE_RATE),
                        "-c:a", "pcm_f32le", str(tmp)])
            data, rate = sf.read(str(tmp), dtype="float32", always_2d=False)
        finally:
            if tmp.exists():
                try:
                    tmp.unlink()
                except OSError:
                    pass

        if data.ndim == 2:
            data = data.mean(axis=1)
        if data.size < 4096:
            raise TopVoiceError("نمونه برای تحلیل طیفی خیلی کوتاه است.")

        freqs, psd = signal.welch(data, rate, nperseg=8192)
        levels = []
        for centre in ReferenceMatcher.BANDS:
            low, high = centre / (2 ** 0.25), centre * (2 ** 0.25)
            mask = (freqs >= low) & (freqs < high)
            # Mean per bin, so bands of different width stay comparable.
            power = psd[mask].mean() if np.any(mask) else 1e-20
            levels.append(10.0 * np.log10(power + 1e-20))
        curve = np.asarray(levels, dtype=float)
        return curve - curve.mean()

    @staticmethod
    def _overlap_matrix() -> "np.ndarray":
        """How much each band's filter is felt at every other band's centre.

        Peaking filters at half-octave spacing overlap heavily, so their gains
        add: asking four neighbouring bands for +6 dB does not produce +6 dB, it
        produces far more. Writing the wanted curve straight into the gains
        therefore overshoots - measurably, it made a full-strength match land
        *further* from the reference than a half-strength one. This matrix is
        what lets the gains be solved for instead of guessed.
        """
        centres = np.asarray(ReferenceMatcher.BANDS, dtype=float)
        rate = float(OUTPUT_SAMPLE_RATE)
        matrix = np.zeros((centres.size, centres.size))
        for j, centre in enumerate(centres):
            # RBJ peaking biquad at +1 dB, evaluated at every band centre.
            amp = 10.0 ** (1.0 / 40.0)
            w0 = 2.0 * np.pi * centre / rate
            alpha = np.sin(w0) / (2.0 * ReferenceMatcher.BAND_Q)
            b = np.array([1 + alpha * amp, -2 * np.cos(w0), 1 - alpha * amp])
            a = np.array([1 + alpha / amp, -2 * np.cos(w0), 1 - alpha / amp])
            _, response = signal.freqz(b, a, worN=2 * np.pi * centres / rate)
            matrix[:, j] = 20.0 * np.log10(np.abs(response) + 1e-12)
        return matrix

    @staticmethod
    def build_match(
        source: str,
        reference: str,
        strength: float = 1.0,
        max_boost_db: float = 6.0,
        max_cut_db: float = 8.0,
    ) -> List[Dict[str, float]]:
        """EQ bands that move `source` toward the balance of `reference`."""
        src = ReferenceMatcher.spectrum(Path(source))
        ref = ReferenceMatcher.spectrum(Path(reference))
        wanted = (ref - src) * max(0.0, min(1.0, float(strength)))

        # Smooth first: a jagged target rings, and the fine structure it would be
        # chasing belongs to one particular utterance rather than to the voice.
        smoothed = wanted.copy()
        for i in range(1, len(wanted) - 1):
            smoothed[i] = 0.25 * wanted[i - 1] + 0.5 * wanted[i] + 0.25 * wanted[i + 1]

        # Solve for gains whose combined response is the wanted curve, with a
        # small ridge term so neighbouring bands cannot trade huge opposite
        # gains that happen to cancel at the centres and ring in between.
        matrix = ReferenceMatcher._overlap_matrix()
        size = matrix.shape[1]
        ridge = 0.35
        gains, *_ = np.linalg.lstsq(
            np.vstack([matrix, ridge * np.eye(size)]),
            np.concatenate([smoothed, np.zeros(size)]), rcond=None)

        bands = []
        for centre, gain in zip(ReferenceMatcher.BANDS, gains):
            clamped = max(-abs(max_cut_db), min(abs(max_boost_db), float(gain)))
            if abs(clamped) < 0.25:          # below audibility; do not add a filter
                continue
            bands.append({"freq": round(centre, 1),
                          "q": ReferenceMatcher.BAND_Q,
                          "gain": round(clamped, 2)})
        return bands

    @staticmethod
    def build_preset(
        source: str,
        reference: str,
        name: str,
        base_preset: Optional[Dict[str, Any]] = None,
        strength: float = 1.0,
        max_boost_db: float = 6.0,
        max_cut_db: float = 8.0,
    ) -> Dict[str, Any]:
        """A signature preset carrying the derived curve as its match layer."""
        bands = ReferenceMatcher.build_match(
            source, reference, strength=strength,
            max_boost_db=max_boost_db, max_cut_db=max_cut_db)

        # The default base is deliberately transparent. Measured: the match EQ on
        # its own closes 86% of the tonal gap, but wrapping it in a normal
        # signature - a de-esser cutting the very 5-8 kHz the curve is lifting,
        # a compressor re-colouring level-dependently - dropped that to 27%.
        # Anything that shapes tone belongs in the curve, not around it.
        preset = json.loads(json.dumps(base_preset)) if base_preset else {
            "adaptive_layer": {"highpass_freq_hz": 40, "highpass_poles": 2,
                               "deesser_intensity": 0.0, "deesser_max_attenuation": 0.5,
                               "deesser_frequency": 0.5},
            "voice_identity_layer": {
                "compression": {"threshold_db": -20.0, "ratio": 1.0, "attack_ms": 25,
                                "release_ms": 120, "makeup_db": 0.0, "knee_db": 6.0}},
            "master_layer": {"default_target_lufs": -16.0,
                             "default_true_peak_dbtp": -1.0, "loudness_range_lra": 7.0},
        }
        preset["profile_name"] = name
        preset["version"] = "1.0.0"
        preset["author"] = f"{APP_NAME} Reference Matcher"
        preset["description"] = (
            f"منحنی تطبیق‌شده با مرجع «{Path(reference).name}». "
            "تعادل تُنال را نزدیک می‌کند؛ هویت صدا تغییر نمی‌کند.")
        preset["match_layer"] = bands
        preset["match_source"] = {
            "reference_file": Path(reference).name,
            "strength": round(float(strength), 3),
            "max_boost_db": float(max_boost_db),
            "max_cut_db": float(max_cut_db),
            "bands_written": len(bands),
        }
        preset["created_at"] = datetime.date.today().isoformat()
        return preset

    @staticmethod
    def distance(a: str, b: str) -> float:
        """RMS difference between two tonal balances, in dB. Lower is closer."""
        return float(np.sqrt(np.mean(
            (ReferenceMatcher.spectrum(Path(a)) - ReferenceMatcher.spectrum(Path(b))) ** 2)))


# =============================================================================
# Character voices
# =============================================================================
class CharacterBuilder:
    """
    Turns a declarative character spec into an FFmpeg chain.

    Presets are data, not filter strings: every field is named, range-checked
    and emitted in a fixed order, so a shared preset cannot smuggle arbitrary
    filter syntax onto a command line and a malformed one fails with a readable
    message instead of a parser error.

    Two honesty rules live in the schema rather than in prose. `kind` separates
    a reproduction of a real signal path - telephone bandwidth is 300-3400 Hz
    because that is what the telephone network is - from a designed effect. And
    nothing here claims to change *who* a voice sounds like: pitch and formants
    move, accent and identity do not, because no filter carries the phonetics
    that make either.
    """

    LIMITS = {
        "pitch_semitones": (-24.0, 24.0),
        "freq_shift_hz": (-2000.0, 2000.0),
        "high_pass": (20.0, 20000.0),
        "low_pass": (20.0, 22000.0),
        "gain": (-24.0, 24.0),
        "q": (0.05, 20.0),
        "freq": (20.0, 20000.0),
    }
    DRIVE_TYPES = ("atan", "tanh", "cubic", "exp", "alg", "quintic", "sin", "erf", "asinh", "hard")

    @staticmethod
    def _clamp(name, value):
        low, high = CharacterBuilder.LIMITS[name]
        result = max(low, min(high, float(value)))
        if abs(result - float(value)) > 1e-9:
            log.warning("character: %s=%s clamped to %s", name, value, result)
        return result

    @staticmethod
    def validate(spec):
        problems = []
        if spec.get("formant") not in (None, "preserved", "shifted"):
            problems.append("formant باید preserved یا shifted باشد.")
        if spec.get("kind") not in ("authentic", "effect"):
            problems.append("kind باید authentic یا effect باشد.")
        band = spec.get("band") or {}
        hp, lp = band.get("high_pass"), band.get("low_pass")
        if hp and lp and float(hp) >= float(lp):
            problems.append(f"باند نامعتبر: high_pass ({hp}) بالاتر از low_pass ({lp}) است.")
        for entry in spec.get("eq") or []:
            if not {"freq", "q", "gain"} <= set(entry.keys()):
                problems.append("هر باند اکولایزر باید freq و q و gain داشته باشد.")
        drive = spec.get("drive")
        if drive and str(drive.get("type", "atan")) not in CharacterBuilder.DRIVE_TYPES:
            problems.append(f"نوع اعوجاج نامعتبر: {drive.get('type')}")
        return problems

    @staticmethod
    def _tempo_chain(factor: float) -> List[str]:
        """atempo stages, each inside the [0.5, 2.0] every build accepts."""
        stages = []
        remaining = factor
        while remaining > 2.0 - 1e-9:
            stages.append("atempo=2.0")
            remaining /= 2.0
        while remaining < 0.5 - 1e-9:
            stages.append("atempo=0.5")
            remaining *= 2.0
        if abs(remaining - 1.0) > 1e-6:
            stages.append("atempo=%.6f" % remaining)
        return stages

    @staticmethod
    def _pitch_chain(semitones: float, formant: str) -> List[str]:
        """Transpose by `semitones`, using whatever this FFmpeg build offers.

        rubberband is the right tool and the only one that can hold the
        formants still, but it is an optional external library that
        Homebrew's build and Chocolatey's do not carry. Where it is
        missing, resampling and then correcting the duration transposes just
        as accurately; what it cannot do is leave the vocal-tract resonances
        where they were, so a "preserved" character comes out sounding like a
        smaller or larger person rather than the same person in a different
        register. A degraded character beats a character that refuses to run.
        """
        ratio = 2 ** (semitones / 12.0)
        if has_filter("rubberband"):
            return ["rubberband=pitch=%.6f:formant=%s:pitchq=quality"
                    % (ratio, formant)]
        if formant == "preserved":
            log.warning(
                "این نسخه‌ی FFmpeg فیلتر rubberband را ندارد؛ زیر و بمی درست "
                "جابه‌جا می‌شود ولی رنگ صدا هم با آن حرکت می‌کند. برای کیفیت "
                "کامل، نسخه‌ی full را نصب کنید.")
        rate = OUTPUT_SAMPLE_RATE
        return (["aresample=%d" % rate,
                 "asetrate=%d" % int(round(rate * ratio)),
                 "aresample=%d" % rate]
                + CharacterBuilder._tempo_chain(1.0 / ratio))

    @staticmethod
    def build(spec):
        problems = CharacterBuilder.validate(spec)
        if problems:
            raise TopVoiceError("کاراکتر نامعتبر است:\n  - " + "\n  - ".join(problems))

        clamp = CharacterBuilder._clamp
        parts = []

        semitones = float(spec.get("pitch_semitones") or 0.0)
        if abs(semitones) > 1e-6:
            semitones = clamp("pitch_semitones", semitones)
            # "preserved" leaves the vocal-tract resonances where they were, so
            # the voice changes register but still reads as a person of the same
            # size. "shifted" moves them along with the pitch, which is what a
            # smaller throat actually does - right for a child, wrong for a
            # narrator who should still sound like an adult.
            formant = spec.get("formant") or "preserved"
            parts.extend(CharacterBuilder._pitch_chain(semitones, formant))

        shift = float(spec.get("freq_shift_hz") or 0.0)
        if abs(shift) > 1e-6:
            # Additive in hertz, so it breaks the harmonic series instead of
            # transposing it. That inharmonicity is the point of the robotic
            # voices, and the reason it must never sit on a pitch target.
            parts.append("afreqshift=shift=%.2f" % clamp("freq_shift_hz", shift))

        band = spec.get("band") or {}
        if band.get("high_pass"):
            parts.append("highpass=f=%.1f:p=2" % clamp("high_pass", band["high_pass"]))
        if band.get("low_pass"):
            parts.append("lowpass=f=%.1f:p=2" % clamp("low_pass", band["low_pass"]))

        for entry in spec.get("eq") or []:
            parts.append("equalizer=f=%.1f:t=q:w=%.2f:g=%.2f"
                         % (clamp("freq", entry["freq"]), clamp("q", entry["q"]),
                            clamp("gain", entry["gain"])))

        sub = spec.get("sub_boost")
        if sub:
            parts.append("asubboost=dry=%.2f:wet=%.2f:decay=%.2f:feedback=%.2f:cutoff=%.1f"
                         % (float(sub["dry"]), float(sub["wet"]), float(sub["decay"]),
                            float(sub["feedback"]), float(sub["cutoff"])))

        exciter = spec.get("exciter")
        if exciter:
            parts.append("aexciter=amount=%.2f:blend=%.2f"
                         % (float(exciter["amount"]), float(exciter["blend"])))

        drive = spec.get("drive")
        if drive:
            parts.append("asoftclip=type=%s:threshold=%.3f"
                         % (str(drive.get("type", "atan")), float(drive["threshold"])))

        crush = spec.get("crush")
        if crush:
            bits = max(1, min(64, int(crush.get("bits", 8))))
            samples = max(1, min(250, int(crush.get("samples", 1))))
            parts.append("acrusher=bits=%d:samples=%d:mode=log" % (bits, samples))

        modulation = spec.get("modulation") or {}
        if modulation.get("vibrato_hz"):
            parts.append("vibrato=f=%.2f:d=%.3f"
                         % (float(modulation["vibrato_hz"]),
                            float(modulation.get("vibrato_depth", 0.1))))
        if modulation.get("tremolo_hz"):
            parts.append("tremolo=f=%.2f:d=%.3f"
                         % (float(modulation["tremolo_hz"]),
                            float(modulation.get("tremolo_depth", 0.1))))

        phaser = spec.get("phaser")
        if phaser:
            parts.append("aphaser=in_gain=%.2f:out_gain=%.2f:delay=%.2f:decay=%.2f:speed=%.2f"
                         % (float(phaser["in_gain"]), float(phaser["out_gain"]),
                            float(phaser["delay"]), float(phaser["decay"]),
                            float(phaser["speed"])))

        flanger = spec.get("flanger")
        if flanger:
            parts.append("flanger=delay=%.2f:depth=%.2f:speed=%.2f"
                         % (float(flanger["delay"]), float(flanger["depth"]),
                            float(flanger["speed"])))

        for echo in spec.get("echo") or []:
            parts.append("aecho=0.8:0.88:%.0f:%.2f"
                         % (float(echo["delay_ms"]), float(echo["decay"])))

        comp = spec.get("compress")
        if comp:
            parts.append("acompressor=threshold=%.1fdB:ratio=%.2f:attack=%.1f:"
                         "release=%.1f:makeup=%.1fdB"
                         % (float(comp["threshold_db"]), float(comp["ratio"]),
                            float(comp["attack_ms"]), float(comp["release_ms"]),
                            float(comp.get("makeup_db", 0))))

        # Several of these chains add gain deliberately; the limiter keeps the
        # result inside the box before loudness normalisation measures it.
        parts.append("alimiter=limit=-1.0dB:level=disabled")
        return ",".join(parts)


def _character_dirs():
    return [d for d in (USER_CHARACTER_DIR, CHARACTER_PRESET_DIR) if d.is_dir()]


def available_characters():
    names = set()
    for folder in _character_dirs():
        names.update(p.stem for p in folder.glob("*.json"))
    return sorted(names)


def load_character(name):
    """Resolve a character by id, failing with the list rather than a guess."""
    wanted = str(name).strip().lower() + ".json"
    candidate = next((d / wanted for d in _character_dirs() if (d / wanted).exists()),
                     CHARACTER_PRESET_DIR / wanted)
    if not candidate.exists():
        as_path = Path(name)
        if as_path.suffix.lower() == ".json" and as_path.exists():
            candidate = as_path
        else:
            raise PresetNotFoundError(
                "کاراکتر «%s» پیدا نشد.\nکاراکترهای موجود: %s"
                % (name, ", ".join(available_characters()) or "(هیچ)"))
    spec = json.loads(candidate.read_text(encoding="utf-8"))
    spec.setdefault("id", candidate.stem)
    return spec


# =============================================================================
# Preset resolution
# =============================================================================
PRESET_ALIASES = {
    "a": "signature_a_natural_authority.json",
    "signature_a": "signature_a_natural_authority.json",
    "b": "signature_b_modern_presence.json",
    "signature_b": "signature_b_modern_presence.json",
    "c": "signature_c_intimate_depth.json",
    "signature_c": "signature_c_intimate_depth.json",
    "master": "my_voice_signature.json",
    "default": "my_voice_signature.json",
    "my_voice_signature": "my_voice_signature.json",
}


def _preset_dirs() -> List[Path]:
    """User presets first: a user copy shadows a shipped one of the same name."""
    return [d for d in (USER_PRESET_DIR, DEFAULT_PRESET_DIR) if d.is_dir()]


def available_presets() -> List[str]:
    names = set()
    for folder in _preset_dirs():
        names.update(p.stem for p in folder.glob("*.json"))
    return sorted(names)


def find_preset_file(name: str) -> Optional[Path]:
    for folder in _preset_dirs():
        candidate = folder / f"{name}.json"
        if candidate.exists():
            return candidate
    return None


# =============================================================================
# Audit log
# =============================================================================
AUDIT_LOG_PATH = USER_DATA_DIR / "processing_audit_log.jsonl"
AUDIT_LOG_MAX_BYTES = 5 * 1024 * 1024


def _append_audit(record: Dict[str, Any]) -> None:
    try:
        if AUDIT_LOG_PATH.exists() and AUDIT_LOG_PATH.stat().st_size > AUDIT_LOG_MAX_BYTES:
            AUDIT_LOG_PATH.replace(AUDIT_LOG_PATH.with_suffix(".jsonl.1"))
        with open(AUDIT_LOG_PATH, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        log.warning("could not write audit log: %s", exc)


# =============================================================================
# Processor
# =============================================================================
class VoiceProcessor:
    """Mastering, video retouching, ducking and format conversion."""

    def __init__(self, preset_path: Optional[str] = None):
        self.preset_path = self.resolve_preset_path(preset_path)
        with open(self.preset_path, "r", encoding="utf-8") as handle:
            self.preset = json.load(handle)
        self.preset_warnings = FiltergraphBuilder.validate_preset(self.preset)
        for warning in self.preset_warnings:
            log.warning("preset '%s': %s", self.preset_path.stem, warning)

    # ------------------------------------------------------------------
    @staticmethod
    def resolve_preset_path(preset_path: Optional[str]) -> Path:
        """
        Resolve a preset name to a file, or fail loudly.

        An unknown name used to fall through to the master signature, so a typo
        rendered with a different voice than the one requested and nothing said
        so. Silent substitution is worse than an error here.
        """
        if preset_path is None:
            candidate = find_preset_file(DEFAULT_SIGNATURE)
            if candidate:
                return candidate
            candidate = DEFAULT_PRESET_DIR / f"{DEFAULT_SIGNATURE}.json"
            raise PresetNotFoundError(
                f"پریست پیش‌فرض پیدا نشد: {candidate}\n"
                f"پریست‌های موجود: {', '.join(available_presets()) or '(هیچ)'}"
            )

        as_path = Path(preset_path)
        if as_path.suffix.lower() == ".json" and as_path.exists():
            return as_path.resolve()

        key = str(preset_path).strip().lower()
        if key in PRESET_ALIASES:
            found = find_preset_file(Path(PRESET_ALIASES[key]).stem)
            if found:
                return found

        found = find_preset_file(key)
        if found:
            return found

        if as_path.exists():
            return as_path.resolve()

        raise PresetNotFoundError(
            f"پریست «{preset_path}» پیدا نشد.\n"
            f"پریست‌های موجود: {', '.join(available_presets()) or '(هیچ)'}"
        )

    # ------------------------------------------------------------------
    @staticmethod
    def _render_targets(output_obj: Path, output_format: str) -> List[Tuple[List[str], Path]]:
        fmt = output_format.lower().strip()
        targets: List[Tuple[List[str], Path]] = []
        if fmt in ("wav", "both"):
            targets.append((["-c:a", "pcm_s16le"], output_obj.with_suffix(".wav")))
        if fmt in ("mp3", "both"):
            require_encoder("mp3", "libmp3lame")
            targets.append((["-c:a", "libmp3lame", "-b:a", "320k"], output_obj.with_suffix(".mp3")))
        if not targets:
            raise ValueError(f"فرمت خروجی نامعتبر است: {output_format!r} (wav | mp3 | both)")
        return targets

    def process_file(
        self,
        input_path: str,
        output_path: Optional[str] = None,
        target_lufs: float = -16.0,
        target_tp: float = -1.0,
        target_lra: float = 7.0,
        mono_lufs: Optional[float] = None,
        character: Optional[str] = None,
        output_format: str = "both",
        remove_silence: bool = False,
        silence_dur: float = 0.8,
        silence_thresh: float = -38.0,
        denoise: bool = False,
        verify_output: bool = True,
        progress_callback: Optional[Callable[[float, str], None]] = None,
        cancel: Optional[threading.Event] = None,
    ) -> Path:
        input_obj = Path(input_path).resolve()
        if not input_obj.exists():
            raise FileNotFoundError(f"فایل پیدا نشد: {input_obj}")

        if input_obj.suffix.lower() in VIDEO_EXTS:
            return self.process_video(
                video_path=str(input_obj), output_path=output_path, target_lufs=target_lufs,
                target_tp=target_tp, target_lra=target_lra, mono_lufs=mono_lufs,
                character=character,
                remove_silence=remove_silence, silence_dur=silence_dur,
                silence_thresh=silence_thresh, denoise=denoise,
                progress_callback=progress_callback, cancel=cancel,
            )

        info = probe_media(input_obj)
        if not info["has_audio"]:
            raise TopVoiceError(f"این فایل هیچ تراک صوتی ندارد: {input_obj.name}")

        # BS.1770 reads a mono file about 3 LU quieter than the same programme as
        # dual mono, which is why Apple publishes two figures. Choosing between
        # them needs the channel count, so it happens here, not in the UI.
        if mono_lufs is not None and info["channels"] == 1:
            log.info("mono source: using %.1f LUFS instead of %.1f", mono_lufs, target_lufs)
            target_lufs = float(mono_lufs)

        if output_path is None:
            out_dir = input_obj.parent / "processed"
            out_dir.mkdir(parents=True, exist_ok=True)
            output_obj = out_dir / f"{input_obj.stem}_Mastered.wav"
        else:
            output_obj = Path(output_path).resolve()
            output_obj.parent.mkdir(parents=True, exist_ok=True)

        targets = self._render_targets(output_obj, output_format)

        if character:
            # A character owns the tone completely, so it replaces the signature
            # chain rather than stacking on it: running a de-esser and presence
            # lift into a 300-3400 Hz telephone band would fight the very thing
            # the character exists to produce. Loudness normalisation still runs
            # afterwards, so a character render meets the platform spec like any
            # other.
            spec = load_character(character)
            filtergraph = resample_filter()
            if denoise:
                filtergraph += ",afftdn=nr=12:nf=-45:tn=1"
            character_graph = CharacterBuilder.build(spec)
            # Checked before rendering rather than after: FFmpeg answers a graph
            # it cannot build with an exit code, which reaches the person as a
            # job that failed for no stated reason.
            require_filters(character_graph, spec.get("name_fa", character))
            filtergraph += "," + character_graph
            if remove_silence:
                filtergraph += (f",silenceremove=stop_periods=-1:"
                                f"stop_duration={silence_dur:.2f}:"
                                f"stop_threshold={silence_thresh:.1f}dB")
            log.info("character '%s' (%s) replaces the signature chain",
                     spec.get("id", character), spec.get("kind"))
        else:
            filtergraph = FiltergraphBuilder.build_filtergraph(
                self.preset, remove_silence=remove_silence, silence_duration=silence_dur,
                silence_threshold=silence_thresh, denoise=denoise,
            )

        def emit(fraction: float, message: str) -> None:
            if progress_callback:
                progress_callback(fraction, message)

        # --- pass 1: measure -------------------------------------------
        emit(0.05, "اندازه‌گیری بلندی صوت (پاس ۱ - EBU R128)...")
        stderr = run_ffmpeg(
            ["-i", str(input_obj), "-af",
             f"{filtergraph},loudnorm=I={target_lufs:.1f}:TP={target_tp:.1f}:"
             f"LRA={target_lra:.1f}:print_format=json",
             "-f", "null", "-"],
            total_seconds=info["duration"],
            on_progress=lambda f: emit(0.05 + 0.35 * f, "اندازه‌گیری بلندی صوت (پاس ۱ - EBU R128)..."),
            cancel=cancel,
        )
        norm_params = self._parse_loudnorm_json(stderr)

        loudnorm_p2 = (
            f"loudnorm=I={target_lufs:.1f}:TP={target_tp:.1f}:LRA={target_lra:.1f}:"
            f"measured_I={norm_params['input_i']}:measured_TP={norm_params['input_tp']}:"
            f"measured_LRA={norm_params['input_lra']}:measured_thresh={norm_params['input_thresh']}:"
            f"offset={norm_params['target_offset']}:linear=true"
        )

        # loudnorm reports which mode it actually chose. Dynamic mode applies a
        # time-varying gain - an uncontrolled compressor on top of the chain - so
        # the fallback is surfaced instead of passing unnoticed.
        norm_type = norm_params.get("normalization_type", "unknown")
        if norm_type != "linear":
            log.warning(
                "loudnorm chose '%s' normalisation for %s; dynamics will differ from linear mode",
                norm_type, input_obj.name,
            )
            emit(0.42, f"هشدار: نرمال‌سازی در حالت {norm_type} انجام شد (نه linear).")

        final_af = (
            f"{filtergraph},{loudnorm_p2},"
            f"{resample_filter(dither=DITHER_METHOD)}"
        )

        # --- pass 2: render --------------------------------------------
        emit(0.45, "اعمال اکولایزر، کمپرسور و رندر نهایی (پاس ۲)...")
        labels = [f"[a{i}]" for i in range(len(targets))]
        if len(targets) == 1:
            graph = f"[0:a]{final_af}{labels[0]}"
        else:
            # "-af" binds to the first output only; a second output would come out
            # of the container completely unprocessed. The split must be explicit.
            graph = f"[0:a]{final_af},asplit={len(targets)}{''.join(labels)}"

        args = ["-i", str(input_obj), "-filter_complex", graph]
        for label, (codec_args, target) in zip(labels, targets):
            args += ["-map", label, *codec_args, "-ar", str(OUTPUT_SAMPLE_RATE), str(target)]

        run_ffmpeg(
            args,
            total_seconds=info["duration"],
            on_progress=lambda f: emit(0.45 + 0.45 * f, "اعمال اکولایزر، کمپرسور و رندر نهایی (پاس ۲)..."),
            cancel=cancel,
        )

        primary = targets[0][1]

        # --- verify -----------------------------------------------------
        verified: Optional[Dict[str, float]] = None
        if verify_output:
            emit(0.93, "راستی‌آزمایی انطباق خروجی با استاندارد...")
            verified = measure_loudness(primary)
            drift = abs(verified["integrated_lufs"] - target_lufs)
            over_tp = verified["true_peak_dbtp"] - target_tp
            if drift > 0.5 or over_tp > 0.3:
                emit(0.95, (
                    f"هشدار انطباق: {verified['integrated_lufs']:.1f} LUFS / "
                    f"{verified['true_peak_dbtp']:.1f} dBTP در برابر هدف "
                    f"{target_lufs:.1f} / {target_tp:.1f}"
                ))
                log.warning("output drifted from target: %s", verified)

        self._write_audit_log(input_obj, primary, target_lufs, target_tp, target_lra,
                              norm_params, verified, character=character)
        emit(1.0, "مسترینگ صدا با موفقیت انجام شد ✅")
        return primary

    # ------------------------------------------------------------------
    @staticmethod
    def _parse_loudnorm_json(stderr: str) -> Dict[str, Any]:
        start = stderr.rfind("{")
        end = stderr.rfind("}")
        if start == -1 or end == -1 or end < start:
            raise FFmpegError("خروجی JSON فیلتر loudnorm یافت نشد.", stderr=stderr)
        try:
            params = json.loads(stderr[start:end + 1])
        except json.JSONDecodeError as exc:
            raise FFmpegError(f"خروجی loudnorm قابل خواندن نبود: {exc}", stderr=stderr) from exc
        required = {"input_i", "input_tp", "input_lra", "input_thresh", "target_offset"}
        missing = required - params.keys()
        if missing:
            raise FFmpegError(f"مقادیر loudnorm ناقص است: {sorted(missing)}", stderr=stderr)
        return params

    # ------------------------------------------------------------------
    def _detect_silences(self, path: Path, threshold_db: float, min_duration: float) -> List[Tuple[float, float]]:
        stderr = run_ffmpeg(
            ["-i", str(path), "-af",
             f"silencedetect=noise={threshold_db:.1f}dB:d={min_duration:.2f}", "-f", "null", "-"]
        )
        spans: List[Tuple[float, float]] = []
        current: Optional[float] = None
        for line in stderr.splitlines():
            begin = re.search(r"silence_start:\s*(-?[\d.]+)", line)
            if begin:
                current = float(begin.group(1))
                continue
            finish = re.search(r"silence_end:\s*(-?[\d.]+)", line)
            if finish and current is not None:
                spans.append((max(0.0, current), float(finish.group(1))))
                current = None
        return spans

    @staticmethod
    def _keep_segments(silences: Sequence[Tuple[float, float]], duration: float,
                       pad: float = 0.15) -> List[Tuple[float, float]]:
        """Invert silence spans, leaving a little padding so speech is not clipped."""
        keeps: List[Tuple[float, float]] = []
        cursor = 0.0
        for start, end in silences:
            seg_end = min(duration, start + pad)
            if seg_end - cursor > 0.05:
                keeps.append((cursor, seg_end))
            cursor = max(cursor, max(0.0, end - pad))
        if duration - cursor > 0.05:
            keeps.append((cursor, duration))
        return keeps

    # ------------------------------------------------------------------
    def process_video(
        self,
        video_path: str,
        output_path: Optional[str] = None,
        target_lufs: float = -15.0,
        target_tp: float = -1.5,
        target_lra: float = 7.0,
        mono_lufs: Optional[float] = None,
        character: Optional[str] = None,
        remove_silence: bool = False,
        silence_dur: float = 0.8,
        silence_thresh: float = -38.0,
        denoise: bool = False,
        bgm_path: Optional[str] = None,
        bgm_volume: float = -22.0,
        bgm_ducking_db: float = 14.0,
        progress_callback: Optional[Callable[[float, str], None]] = None,
        cancel: Optional[threading.Event] = None,
    ) -> Path:
        """
        Master the voice track and remux it against the untouched video stream.

        With silence removal off the video is stream-copied, so picture quality is
        bit-identical. With it on the picture must be re-encoded, because cutting
        only the audio would slide it out of sync with the speaker's lips.
        """
        video_obj = Path(video_path).resolve()
        if not video_obj.exists():
            raise FileNotFoundError(f"فایل ویدیو پیدا نشد: {video_obj}")

        info = probe_media(video_obj)
        if not info["has_video"]:
            raise TopVoiceError(f"این فایل تراک تصویری ندارد: {video_obj.name}")
        if not info["has_audio"]:
            raise TopVoiceError(
                f"ویدیوی «{video_obj.name}» هیچ تراک صوتی ندارد و چیزی برای مسترینگ وجود ندارد."
            )

        if output_path is None:
            out_dir = video_obj.parent / "processed_videos"
            out_dir.mkdir(parents=True, exist_ok=True)
            output_obj = out_dir / f"{video_obj.stem}_Mastered{video_obj.suffix}"
        else:
            output_obj = Path(output_path).resolve()
            output_obj.parent.mkdir(parents=True, exist_ok=True)

        codec, bitrate = CONTAINER_AUDIO_CODEC.get(
            output_obj.suffix.lower(), DEFAULT_VIDEO_AUDIO_CODEC
        )
        bitrate = clamp_bitrate(codec, bitrate, info["channels"] or 1)

        temp_dir = Path(tempfile.gettempdir())
        uid = uuid.uuid4().hex[:8]
        temp_audio = temp_dir / f"topvoice_ext_{uid}.wav"
        temp_mastered = temp_dir / f"topvoice_mst_{uid}.wav"
        temp_ducked = temp_dir / f"topvoice_dck_{uid}.wav"
        temps = [temp_audio, temp_mastered, temp_ducked]

        def emit(fraction: float, message: str) -> None:
            if progress_callback:
                progress_callback(fraction, message)

        try:
            emit(0.05, "استخراج صدای ویدیو...")
            # 32-bit float keeps the intermediate clean: the EQ and compressor
            # still have to run on it, so quantising to 16 bit here would add
            # noise the mastering stage then amplifies.
            run_ffmpeg(
                ["-i", str(video_obj), "-vn", "-map", "0:a:0", "-c:a", "pcm_f32le",
                 "-ar", str(OUTPUT_SAMPLE_RATE), str(temp_audio)],
                total_seconds=info["duration"],
                on_progress=lambda f: emit(0.05 + 0.10 * f, "استخراج صدای ویدیو..."),
                cancel=cancel,
            )

            emit(0.18, "شفاف‌سازی و مسترینگ صدای گوینده...")
            self.process_file(
                input_path=str(temp_audio), output_path=str(temp_mastered),
                target_lufs=target_lufs, target_tp=target_tp, target_lra=target_lra,
                mono_lufs=mono_lufs, character=character, output_format="wav",
                remove_silence=False, denoise=denoise, verify_output=False,
                progress_callback=lambda f, m: emit(0.18 + 0.42 * f, m),
                cancel=cancel,
            )

            final_audio = temp_mastered
            if bgm_path and Path(bgm_path).exists():
                emit(0.62, "میکس موزیک پس‌زمینه با داکینگ هوشمند...")
                self.mix_with_ducking(
                    voice_wav=str(temp_mastered), bgm_audio_path=bgm_path,
                    output_path=str(temp_ducked), bgm_level_db=bgm_volume,
                    ducking_depth_db=bgm_ducking_db, cancel=cancel,
                )
                final_audio = temp_ducked

            if remove_silence:
                emit(0.70, "شناسایی و حذف سکوت‌ها از تصویر و صدا...")
                self._remux_with_silence_cut(
                    video_obj, final_audio, output_obj, info, codec, bitrate,
                    silence_thresh, silence_dur, emit, cancel,
                )
            else:
                emit(0.78, "ریمکس صدا به ویدیو با حفظ ۱۰۰٪ کیفیت تصویر...")
                run_ffmpeg(
                    ["-i", str(video_obj), "-i", str(final_audio),
                     "-map", "0:v:0", "-map", "1:a:0",
                     "-map", "0:s?", "-c:s", "copy",
                     "-map_metadata", "0", "-map_chapters", "0",
                     "-c:v", "copy", "-c:a", codec, "-b:a", bitrate,
                     "-shortest", str(output_obj)],
                    total_seconds=info["duration"],
                    on_progress=lambda f: emit(0.78 + 0.20 * f, "ریمکس صدا به ویدیو..."),
                    cancel=cancel,
                )

            emit(1.0, "ویدیوی آموزشی با صدای مسترشده آماده شد ✅")
            return output_obj
        finally:
            for item in temps:
                if item.exists():
                    try:
                        item.unlink()
                    except OSError:
                        log.debug("could not remove temp file %s", item)

    def _remux_with_silence_cut(
        self, video_obj: Path, audio_path: Path, output_obj: Path, info: Dict[str, Any],
        codec: str, bitrate: str, silence_thresh: float, silence_dur: float,
        emit: Callable[[float, str], None], cancel: Optional[threading.Event],
    ) -> None:
        silences = self._detect_silences(audio_path, silence_thresh, silence_dur)
        keeps = self._keep_segments(silences, info["duration"])

        if not silences or len(keeps) < 2:
            emit(0.78, "سکوت قابل حذفی پیدا نشد؛ ریمکس بدون افت کیفیت انجام می‌شود.")
            run_ffmpeg(
                ["-i", str(video_obj), "-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0",
                 "-c:v", "copy", "-c:a", codec, "-b:a", bitrate, "-shortest", str(output_obj)],
                total_seconds=info["duration"], cancel=cancel,
            )
            return

        # Each kept span becomes a term in the select expression. Very long
        # expressions make ffmpeg's parser crawl, so the cut is skipped rather
        # than producing a render that appears to hang.
        MAX_SEGMENTS = 300
        if len(keeps) > MAX_SEGMENTS:
            log.warning("too many silence segments (%d); skipping the cut", len(keeps))
            emit(0.78, f"تعداد سکوت‌ها ({len(keeps)}) بیش از حد است؛ حذف سکوت انجام نشد.")
            run_ffmpeg(
                ["-i", str(video_obj), "-i", str(audio_path), "-map", "0:v:0", "-map", "1:a:0",
                 "-c:v", "copy", "-c:a", codec, "-b:a", bitrate, "-shortest", str(output_obj)],
                total_seconds=info["duration"], cancel=cancel,
            )
            return

        expr = "+".join(f"between(t\\,{a:.3f}\\,{b:.3f})" for a, b in keeps)
        kept = sum(b - a for a, b in keeps)
        emit(0.74, f"حذف {len(silences)} سکوت - مدت نهایی {kept:.0f} از {info['duration']:.0f} ثانیه.")

        graph = (
            f"[0:v]select='{expr}',setpts=N/FRAME_RATE/TB[v];"
            f"[1:a]aselect='{expr}',asetpts=N/SR/TB[a]"
        )
        run_ffmpeg(
            ["-i", str(video_obj), "-i", str(audio_path), "-filter_complex", graph,
             "-map", "[v]", "-map", "[a]",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-pix_fmt", "yuv420p",
             "-c:a", codec, "-b:a", bitrate, str(output_obj)],
            total_seconds=kept,
            on_progress=lambda f: emit(0.74 + 0.24 * f, "رمزگذاری مجدد ویدیو پس از حذف سکوت..."),
            cancel=cancel,
        )

    # ------------------------------------------------------------------
    def mix_with_ducking(
        self,
        voice_wav: str,
        bgm_audio_path: str,
        output_path: str,
        bgm_level_db: float = -22.0,
        ducking_depth_db: float = 14.0,
        cancel: Optional[threading.Event] = None,
    ) -> Path:
        """
        Mix background music under a voice track with sidechain ducking.

        The ducking depth is honoured as an actual dB figure. A compressor's
        steady-state reduction is (L - T) * (1 - 1/R), so the threshold is placed
        a known distance under the measured voice level and the ratio is solved
        for that distance - otherwise the control means nothing, and a fixed
        threshold above normal speech level ducks by nothing at all.
        """
        voice_path = Path(voice_wav).resolve()
        bgm_path = Path(bgm_audio_path).resolve()
        out_path = Path(output_path).resolve()
        out_path.parent.mkdir(parents=True, exist_ok=True)

        voice_loudness = measure_loudness(voice_path)
        voice_level_db = voice_loudness["integrated_lufs"]

        # The closed-form ratio assumes a hard knee and a peak detector, while
        # sidechaincompress uses a soft knee and an RMS detector, which together
        # over-reduce by a consistent ~11% plus 1 dB. Inverting that measured
        # relationship brings the slider to within ~0.5 dB of what it claims.
        requested = max(0.0, float(ducking_depth_db))
        depth = max(0.5, (requested - DUCK_CAL_OFFSET_DB) / DUCK_CAL_SLOPE)
        headroom = DUCK_HEADROOM_DB
        threshold_db = voice_level_db - (depth + headroom)
        threshold_lin = min(1.0, max(0.000977, 10.0 ** (threshold_db / 20.0)))
        ratio = max(1.0, (depth + headroom) / headroom)
        bgm_gain = 10.0 ** (float(bgm_level_db) / 20.0)

        log.info(
            "ducking: voice %.1f LUFS, threshold %.1f dB, ratio %.2f -> %.1f dB requested",
            voice_level_db, threshold_db, ratio, requested,
        )

        filter_complex = (
            f"[1:a]volume={bgm_gain:.4f},aloop=loop=-1:size=2e+09[bgm_inf];"
            f"[bgm_inf][0:a]sidechaincompress="
            f"threshold={threshold_lin:.6f}:ratio={ratio:.2f}:attack=40:release=500[ducked];"
            # amix scales every input by 1/n unless told otherwise, which costs a
            # two-input mix a flat 6 dB on the voice that nothing downstream
            # restores. The limiter catches peaks that removing it exposes.
            f"[0:a][ducked]amix=inputs=2:duration=first:dropout_transition=2:normalize=0[mixed];"
            f"[mixed]alimiter=limit=-1.0dB:level=disabled[out]"
        )

        run_ffmpeg(
            ["-i", str(voice_path), "-i", str(bgm_path), "-filter_complex", filter_complex,
             "-map", "[out]", "-c:a", "pcm_s16le", "-ar", str(OUTPUT_SAMPLE_RATE), str(out_path)],
            cancel=cancel,
        )
        return out_path

    # ------------------------------------------------------------------
    def convert_media(
        self,
        input_path: str,
        output_path: str,
        target_format: str = "mp3",
        sample_rate: int = OUTPUT_SAMPLE_RATE,
        bitrate: str = "320k",
        cancel: Optional[threading.Event] = None,
    ) -> Path:
        inp = Path(input_path).resolve()
        if not inp.exists():
            raise FileNotFoundError(f"فایل پیدا نشد: {inp}")
        out = Path(output_path).resolve()
        out.parent.mkdir(parents=True, exist_ok=True)
        if out == inp:
            raise ValueError("مسیر خروجی با مسیر ورودی یکسان است.")

        fmt = target_format.lower().strip()
        if fmt not in CONVERTER_CODECS:
            raise ValueError(
                f"فرمت «{target_format}» پشتیبانی نمی‌شود. "
                f"فرمت‌های مجاز: {', '.join(sorted(CONVERTER_CODECS))}"
            )

        info = probe_media(inp)
        if not info["has_audio"]:
            raise TopVoiceError(f"این فایل هیچ تراک صوتی ندارد: {inp.name}")

        codec_args = CONVERTER_CODECS[fmt]
        require_encoder(fmt, codec_args[codec_args.index("-c:a") + 1])
        args = ["-i", str(inp), "-vn", "-map", "0:a:0", *codec_args]
        if fmt not in ("wav", "flac"):
            codec_name = codec_args[codec_args.index("-c:a") + 1]
            args += ["-b:a", clamp_bitrate(codec_name, bitrate, info["channels"] or 1)]
        if fmt != "opus":                       # Opus is always 48 kHz internally
            args += ["-ar", str(sample_rate)]
        if fmt == "wav" and has_soxr():
            args += ["-resampler", "soxr"]
        args.append(str(out))
        run_ffmpeg(args, total_seconds=info["duration"], cancel=cancel)
        return out

    # ------------------------------------------------------------------
    def _write_audit_log(
        self, input_path: Path, output_path: Path, target_lufs: float, target_tp: float,
        target_lra: float, norm_params: Dict[str, Any], verified: Optional[Dict[str, float]],
        character: Optional[str] = None,
    ) -> None:
        record = {
            "timestamp": datetime.datetime.now().isoformat(timespec="seconds"),
            "app_version": APP_VERSION,
            "input_file": input_path.name,
            "output_file": output_path.name,
            "character": character,
            "profile_name": None if character else self.preset.get("profile_name"),
            "profile_version": self.preset.get("version"),
            "target_lufs": target_lufs,
            "target_tp": target_tp,
            "target_lra": target_lra,
            "measured_input_i": norm_params.get("input_i"),
            "measured_input_tp": norm_params.get("input_tp"),
            "normalization_type": norm_params.get("normalization_type"),
            "offset_applied": norm_params.get("target_offset"),
        }
        if verified:
            record["verified_output_lufs"] = verified["integrated_lufs"]
            record["verified_output_tp"] = verified["true_peak_dbtp"]
            record["compliant"] = bool(
                abs(verified["integrated_lufs"] - target_lufs) <= 0.5
                and verified["true_peak_dbtp"] - target_tp <= 0.3
            )
        _append_audit(record)


# =============================================================================
# Watch folder
# =============================================================================
class WatchFolderDaemon:
    """Processes anything dropped into an input folder, without losing files."""

    def __init__(
        self,
        watch_dir: Optional[Path] = None,
        output_dir: Optional[Path] = None,
        archive_dir: Optional[Path] = None,
        failed_dir: Optional[Path] = None,
        preset: Optional[str] = "my_voice_signature",
        target_lufs: float = -15.0,
        target_tp: float = -1.5,
        target_lra: float = 7.0,
        mono_lufs: Optional[float] = None,
        character: Optional[str] = None,
        remove_silence: bool = False,
        poll_interval: float = 2.0,
    ):
        base = AUTO_PROCESS_DIR
        self.watch_dir = Path(watch_dir or base / "Input").resolve()
        self.output_dir = Path(output_dir or base / "Output").resolve()
        self.archive_dir = Path(archive_dir or base / "Archive").resolve()
        self.failed_dir = Path(failed_dir or base / "Failed").resolve()
        for folder in (self.watch_dir, self.output_dir, self.archive_dir, self.failed_dir):
            folder.mkdir(parents=True, exist_ok=True)

        self.target_lufs = target_lufs
        self.target_tp = target_tp
        self.target_lra = target_lra
        self.mono_lufs = mono_lufs
        self.character = character
        self.remove_silence = remove_silence
        self.poll_interval = poll_interval
        self.running = False
        self.processor = VoiceProcessor(preset_path=preset)
        self._thread: Optional[threading.Thread] = None
        self._sizes: Dict[Path, int] = {}

    def start(self, log_callback: Optional[Callable[[str], None]] = None) -> None:
        if self.running:
            return
        self.running = True
        self._thread = threading.Thread(target=self._watch_loop, args=(log_callback,), daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        """Stop accepting work and wait for the file in flight to finish."""
        self.running = False
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=timeout)

    def _is_file_ready(self, file_path: Path) -> bool:
        """
        True once the file has stopped growing.

        Opening it for reading is not a test of anything on Windows: Explorer
        shares the destination file for reading while the copy is still running,
        so the old check passed happily on half-copied video.
        """
        try:
            size = file_path.stat().st_size
        except OSError:
            return False
        if size == 0:
            return False
        previous = self._sizes.get(file_path)
        self._sizes[file_path] = size
        return previous == size

    def _process_one(self, file_path: Path, log_cb: Callable[[str], None]) -> None:
        is_video = file_path.suffix.lower() in VIDEO_EXTS
        if is_video:
            out_file = self.output_dir / f"{file_path.stem}_Mastered{file_path.suffix}"
            self.processor.process_video(
                video_path=str(file_path), output_path=str(out_file),
                target_lufs=self.target_lufs, target_tp=self.target_tp,
                target_lra=self.target_lra, mono_lufs=self.mono_lufs,
                character=self.character, remove_silence=self.remove_silence,
            )
        else:
            out_file = self.output_dir / f"{file_path.stem}_Mastered.mp3"
            self.processor.process_file(
                input_path=str(file_path), output_path=str(out_file),
                target_lufs=self.target_lufs, target_tp=self.target_tp,
                target_lra=self.target_lra, mono_lufs=self.mono_lufs,
                character=self.character, output_format="both",
                remove_silence=self.remove_silence,
            )
        self._move_aside(file_path, self.archive_dir)
        log_cb(f"[پایش] مسترینگ تکمیل شد: {out_file.name}")

    @staticmethod
    def _move_aside(file_path: Path, target_dir: Path) -> Path:
        destination = target_dir / file_path.name
        if destination.exists():
            destination = target_dir / f"{file_path.stem}_{int(time.time())}{file_path.suffix}"
        shutil.move(str(file_path), str(destination))
        return destination

    def _watch_loop(self, log_callback: Optional[Callable[[str], None]]) -> None:
        log_cb = log_callback or (lambda message: log.info("%s", message))
        log_cb(f"[پایش] پوشه فعال شد: {self.watch_dir}")

        while self.running:
            try:
                for file_path in sorted(self.watch_dir.iterdir()):
                    if not self.running:
                        break
                    if not file_path.is_file() or file_path.suffix.lower() not in MEDIA_EXTS:
                        continue
                    if not self._is_file_ready(file_path):
                        continue

                    self._sizes.pop(file_path, None)
                    log_cb(f"[پایش] فایل جدید: {file_path.name} - شروع مسترینگ...")
                    try:
                        self._process_one(file_path, log_cb)
                    except Exception as exc:
                        # A failing file used to stay in the folder and be retried
                        # every poll, forever. It is quarantined instead so the
                        # rest of the queue keeps moving.
                        log.exception("watch folder failed on %s", file_path.name)
                        try:
                            self._move_aside(file_path, self.failed_dir)
                            log_cb(f"[پایش] خطا در «{file_path.name}» - به پوشه Failed منتقل شد: {exc}")
                        except OSError as move_exc:
                            log_cb(f"[پایش] خطا در «{file_path.name}» و انتقال هم ناموفق بود: {move_exc}")
                            self.running = False
            except Exception as exc:
                log.exception("watch loop error")
                log_cb(f"[پایش] خطای حلقه: {exc}")
            time.sleep(self.poll_interval)

        log_cb("[پایش] متوقف شد.")


# =============================================================================
# CLI
# =============================================================================
def _configure_logging(verbose: bool) -> None:
    logging.basicConfig(
        level=logging.DEBUG if verbose else logging.INFO,
        format="%(levelname)s | %(message)s",
        stream=sys.stderr,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        prog="voice_signature_engine",
        description=f"{APP_NAME} - موتور مسترینگ صدا و روتوش ویدیو",
        epilog=CREDIT,
    )
    parser.add_argument("-i", "--input", help="مسیر فایل صوتی یا ویدیویی ورودی")
    parser.add_argument("-o", "--output", help="مسیر فایل خروجی")
    parser.add_argument("-p", "--profile", default=None,
                        help="نام پروفایل یا مسیر JSON (پیش‌فرض: پیشنهاد پلتفرم)")
    parser.add_argument("--target-lufs", type=float, default=-15.0, help="بلندی هدف (پیش‌فرض ‎-15.0)")
    parser.add_argument("--true-peak", type=float, default=-1.5, help="سقف True Peak بر حسب dBTP")
    parser.add_argument("--lra", type=float, default=7.0, help="دامنه‌ی بلندی هدف (LU)")
    parser.add_argument("--platform", choices=list(PLATFORM_PRESETS),
                        help="اعمال مشخصات کامل یک پلتفرم (بلندی، پیک، دامنه، هدف مونو)")
    parser.add_argument("--list-platforms", action="store_true", help="فهرست پلتفرم‌ها و مشخصاتشان")
    parser.add_argument("--character", help="اعمال یک کاراکتر صوتی به‌جای امضا")
    parser.add_argument("--match-reference", metavar="FILE",
                        help="ساخت پریست از روی تعادل تُنال یک فایل مرجع")
    parser.add_argument("--match-name", metavar="NAME", default="matched_reference",
                        help="نام پریست ساخته‌شده از مرجع")
    parser.add_argument("--match-strength", type=float, default=1.0,
                        help="شدت تطبیق، از ۰ تا ۱ (پیش‌فرض ۱)")
    parser.add_argument("--list-characters", action="store_true",
                        help="فهرست کاراکترهای صوتی موجود")
    parser.add_argument("--platform-signature", action="store_true",
                        help="به‌جای امضای شخصی، از امضای پیشنهادی پلتفرم استفاده کن")
    parser.add_argument("-f", "--format", choices=["wav", "mp3", "both"], default="both")
    parser.add_argument("--remove-silence", action="store_true", help="حذف خودکار سکوت‌ها")
    parser.add_argument("--denoise", action="store_true", help="کاهش نویز زمینه پیش از مسترینگ")
    parser.add_argument("--bgm", help="فایل موزیک پس‌زمینه برای میکس با داکینگ")
    parser.add_argument("--bgm-level", type=float, default=-22.0, help="ولوم موزیک پس‌زمینه (dB)")
    parser.add_argument("--duck-db", type=float, default=15.0, help="عمق داکینگ بر حسب دسی‌بل")
    parser.add_argument("--analyze", action="store_true", help="فقط تحلیل آکوستیک و چاپ گزارش")
    parser.add_argument("--make-preset", metavar="NAME", help="ساخت پریست جدید از تحلیل صدا")
    parser.add_argument("--list-presets", action="store_true", help="فهرست پریست‌های موجود")
    parser.add_argument("--watch-folder", action="store_true", help="اجرای پایش خودکار پوشه")
    parser.add_argument("-v", "--verbose", action="store_true", help="لاگ کامل")
    args = parser.parse_args()

    _configure_logging(args.verbose)

    try:
        ensure_ffmpeg()
    except FFmpegMissingError as exc:
        print(f"\n{exc}\n", file=sys.stderr)
        return 2

    try:
        if args.list_characters:
            groups = {}
            for name in available_characters():
                spec = load_character(name)
                groups.setdefault(spec.get("category", "other"), []).append(spec)
            titles = {"authentic": "بازتولید مسیرهای واقعی سیگنال",
                      "voice": "شخصیت گوینده", "fantasy": "فانتزی",
                      "digital": "دیجیتال و رباتیک"}
            for category, specs in groups.items():
                print()
                print(titles.get(category, category))
                for spec in sorted(specs, key=lambda x: x.get("order", 999)):
                    tag = "واقعی" if spec["kind"] == "authentic" else "جلوه"
                    pitch = spec.get("pitch_semitones")
                    pitch_txt = f"  [{pitch:+g} نیم‌پرده]" if pitch else ""
                    print(f"  {spec['id']:16s} {spec['name_fa']}{pitch_txt}  ({tag})")
                    print(f"                   {spec['note_fa']}")
            return 0

        if args.list_platforms:
            for name, spec in PLATFORM_PRESETS.items():
                tag = {"published": "استاندارد منتشرشده",
                       "measured": "رفتار اندازه‌گیری‌شده",
                       "engineering": "انتخاب مهندسی"}[spec["authority"]]
                print()
                print(name)
                print(f"  {spec['target_lufs']:.1f} LUFS استریو / {spec['mono_lufs']:.1f} مونو"
                      f"  |  {spec['target_tp']:.1f} dBTP  |  LRA {spec['target_lra']:.0f}"
                      f"  |  {'نرمال‌سازی می‌کند' if spec['normalises'] else 'نرمال‌سازی نمی‌کند'}")
                print(f"  [{tag}] {spec['source']}")
                print(f"  امضای پیشنهادی: {spec['signature']}")
            return 0

        if args.list_presets:
            print(f"{APP_NAME} - پریست‌های موجود:")
            for name in available_presets():
                print(f"  - {name}")
            return 0

        if args.analyze or args.make_preset:
            if not args.input:
                parser.error("برای تحلیل، ‎--input لازم است.")
            report = VoiceAnalyzer.analyze_audio(args.input)
            if args.make_preset:
                preset = VoiceAnalyzer.build_preset_from_analysis(report, args.make_preset)
                dest = (Path(args.output) if args.output
                        else writable_preset_dir() / f"{args.make_preset}.json")
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_text(json.dumps(preset, indent=2, ensure_ascii=False), encoding="utf-8")
                print(f"پریست ساخته شد: {dest}")
            else:
                print(json.dumps(report, indent=2, ensure_ascii=False))
            return 0

        if args.watch_folder:
            print(f"[{APP_NAME}] پایش خودکار فعال است. برای توقف Ctrl+C بزنید.")
            wf_spec = PLATFORM_PRESETS.get(args.platform) if args.platform else None
            daemon = WatchFolderDaemon(
                preset=(args.profile
                        or ((wf_spec or {}).get("signature") if args.platform_signature else None)
                        or DEFAULT_SIGNATURE),
                target_lufs=(wf_spec or {}).get("target_lufs", args.target_lufs),
                target_tp=(wf_spec or {}).get("target_tp", args.true_peak),
                target_lra=(wf_spec or {}).get("target_lra", args.lra),
                mono_lufs=(wf_spec or {}).get("mono_lufs"),
                remove_silence=args.remove_silence,
            )
            daemon.start(log_callback=print)
            try:
                while daemon.running:
                    time.sleep(0.5)
            except KeyboardInterrupt:
                print("\nدر حال توقف؛ فایل در حال پردازش تا پایان ادامه می‌یابد...")
                daemon.stop()
            return 0

        if not args.input:
            parser.print_help()
            return 0

        target_lufs, target_tp, target_lra, mono_lufs = (
            args.target_lufs, args.true_peak, args.lra, None)
        profile = args.profile
        if args.platform:
            spec = PLATFORM_PRESETS[args.platform]
            target_lufs = spec["target_lufs"]
            target_tp = spec["target_tp"]
            target_lra = spec["target_lra"]
            mono_lufs = spec["mono_lufs"]
            print(f"پلتفرم: {args.platform}  ->  {target_lufs:.1f} LUFS / "
                  f"{target_tp:.1f} dBTP / LRA {target_lra:.0f}")
            if profile is None and args.platform_signature:
                profile = spec["signature"]
                print(f"امضای پیشنهادی پلتفرم اعمال شد: {profile}")
                print(f"  {spec['signature_reason']}")
            elif profile is None:
                print(f"امضای پیشنهادی این پلتفرم «{spec['signature']}» است "
                      f"(برای اعمالش ‎--platform-signature را بدهید).")
        if profile is None:
            profile = DEFAULT_SIGNATURE

        if args.character:
            load_character(args.character)        # fail early on a bad name

        if args.match_reference:
            if not args.input:
                parser.error("برای تطبیق مرجع، ‎--input لازم است.")
            before = ReferenceMatcher.distance(args.input, args.match_reference)
            preset = ReferenceMatcher.build_preset(
                source=args.input, reference=args.match_reference,
                name=args.match_name, strength=args.match_strength)
            dest = writable_preset_dir() / f"{args.match_name}.json"
            dest.write_text(json.dumps(preset, indent=2, ensure_ascii=False), encoding="utf-8")
            print(f"پریست تطبیق ساخته شد: {dest}")
            print(f"  فاصله‌ی تُنال پیش از تطبیق: {before:.2f} dB")
            print(f"  باندهای نوشته‌شده: {len(preset['match_layer'])}")
            for band in preset["match_layer"]:
                print(f"    {band['freq']:>7.1f} Hz  {band['gain']:+6.2f} dB")
            profile = str(dest)

        processor = VoiceProcessor(preset_path=profile)
        for warning in processor.preset_warnings:
            print(f"هشدار پریست: {warning}", file=sys.stderr)

        def report(fraction: float, message: str) -> None:
            print(f"[{fraction * 100:5.1f}%] {message}")

        inp = Path(args.input)
        if inp.suffix.lower() in VIDEO_EXTS:
            out = processor.process_video(
                video_path=str(inp), output_path=args.output, target_lufs=target_lufs,
                target_tp=target_tp, target_lra=target_lra, mono_lufs=mono_lufs,
                character=args.character, remove_silence=args.remove_silence,
                denoise=args.denoise, bgm_path=args.bgm, bgm_volume=args.bgm_level,
                bgm_ducking_db=args.duck_db, progress_callback=report,
            )
        else:
            out = processor.process_file(
                input_path=str(inp), output_path=args.output, target_lufs=target_lufs,
                target_tp=target_tp, target_lra=target_lra, mono_lufs=mono_lufs,
                character=args.character, output_format=args.format,
                remove_silence=args.remove_silence, denoise=args.denoise,
                progress_callback=report,
            )
        print(f"\nخروجی: {out}")
        return 0

    except CancelledError:
        print("لغو شد.", file=sys.stderr)
        return 130
    except TopVoiceError as exc:
        print(f"\nخطا: {exc}\n", file=sys.stderr)
        return 1
    except FileNotFoundError as exc:
        print(f"\nخطا: {exc}\n", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
