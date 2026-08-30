#!/usr/bin/env python3
"""
TOPVOICE AI over HTTP.

The desktop application and this share one engine: voice_signature_engine is
imported unchanged, and every number this serves - loudness targets, character
specifications, the measured ducking depth - is the number the test suite
already checks. This module adds no audio behaviour of its own. It accepts a
file, hands it to a queued job, and hands back the result.

Everything here assumes the link is public, because it is. Uploads are capped,
job kinds are whitelisted, filenames from the browser are never trusted as
paths, and the client that started a job is the only one who can read or stop
it. Files are deleted on a timer whether or not anyone collected them.

    python web/server.py                    # http://127.0.0.1:8000
    uvicorn web.server:app --host 0.0.0.0   # behind a reverse proxy

ساخته شده توسط تیم اوراتوس
"""
from __future__ import annotations

import os
import re
import shutil
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import (Cookie, FastAPI, File, Form, HTTPException, Request,
                     Response, UploadFile)
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from voice_signature_engine import (  # noqa: E402
    APP_VERSION, CONVERTER_CODECS, PLATFORM_PRESETS, TopVoiceError,
    ReferenceMatcher, VoiceAnalyzer, VoiceProcessor, available_characters, available_presets,
    ensure_ffmpeg, load_character, probe_media, writable_formats, writable_preset_dir)

PROFILE_LABELS: Dict[str, str] = {
    "my_voice_signature": "امضای شخصی (Frozen v1.0)",
    "signature_a_natural_authority": "Signature A - اقتدار طبیعی",
    "signature_b_modern_presence": "Signature B - حضور مدرن",
    "signature_c_intimate_depth": "Signature C - عمق صمیمی",
}

sys.path.insert(0, str(Path(__file__).resolve().parent))
from jobs import Job, JobManager, State  # noqa: E402


# ---------------------------------------------------------------------------
# Limits. A public link has no account behind it, so these are the only thing
# between a visitor and the machine.
# ---------------------------------------------------------------------------
def _int_env(name: str, default: int) -> int:
    try:
        return max(1, int(os.environ.get(name, default)))
    except (TypeError, ValueError):
        return default


MAX_UPLOAD_MB = _int_env("TOPVOICE_MAX_UPLOAD_MB", 500)
MAX_UPLOAD_BYTES = MAX_UPLOAD_MB * 1024 * 1024
WORKERS = _int_env("TOPVOICE_WORKERS", max(1, (os.cpu_count() or 2) // 2))
PER_CLIENT = _int_env("TOPVOICE_PER_CLIENT", 2)
RETAIN_MINUTES = _int_env("TOPVOICE_RETAIN_MINUTES", 30)
MAX_JOBS = _int_env("TOPVOICE_MAX_JOBS", 200)

UPLOAD_ROOT = Path(os.environ.get("TOPVOICE_WORK_DIR")
                   or (Path(tempfile.gettempdir()) / "topvoice_web"))
UPLOAD_ROOT.mkdir(parents=True, exist_ok=True)

AUDIO_EXT = {".wav", ".mp3", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".wma", ".aiff"}
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v"}
ALLOWED_EXT = AUDIO_EXT | VIDEO_EXT

manager = JobManager(workers=WORKERS, per_client=PER_CLIENT,
                     retain_seconds=RETAIN_MINUTES * 60, max_jobs=MAX_JOBS)

app = FastAPI(title="TOPVOICE AI", version=APP_VERSION, docs_url=None, redoc_url=None)


# ---------------------------------------------------------------------------
# Identity. No accounts: a client is an opaque cookie, which is enough to keep
# one visitor's jobs separate from another's and to enforce a per-visitor quota.
# It authorises nothing else and is not treated as a secret.
# ---------------------------------------------------------------------------
CLIENT_COOKIE = "tv_client"


def client_id(response: Response, existing: Optional[str]) -> str:
    if existing and re.fullmatch(r"[0-9a-f]{32}", existing):
        return existing
    fresh = uuid.uuid4().hex
    response.set_cookie(CLIENT_COOKIE, fresh, max_age=7 * 24 * 3600,
                        httponly=True, samesite="lax")
    return fresh


def safe_stem(name: str) -> str:
    """A filename from a browser is a label, never a path.

    Everything is written into a directory this process made, under a name
    this process chose; the visitor's name only survives as a hint so their
    download is recognisable.
    """
    stem = Path(name or "audio").stem
    stem = re.sub(r"[^\w؀-ۿ .\-]+", "", stem, flags=re.UNICODE).strip()
    return (stem or "audio")[:60]


def checked_suffix(name: str) -> str:
    suffix = Path(name or "").suffix.lower()
    if suffix not in ALLOWED_EXT:
        raise HTTPException(415, "این نوع فایل پشتیبانی نمی‌شود: "
                                 + (suffix or "بدون پسوند"))
    return suffix


async def store_upload(upload: UploadFile, workdir: Path, label: str) -> Path:
    """Stream to disk, refusing anything over the cap while it arrives.

    Content-Length is a claim, not a fact, so the running total is what stops
    an oversized body rather than the declared size.
    """
    suffix = checked_suffix(upload.filename or "")
    target = workdir / (label + suffix)
    written = 0
    with target.open("wb") as handle:
        while True:
            chunk = await upload.read(1024 * 1024)
            if not chunk:
                break
            written += len(chunk)
            if written > MAX_UPLOAD_BYTES:
                handle.close()
                target.unlink(missing_ok=True)
                raise HTTPException(
                    413, "حجم فایل بیش از حد مجاز است (سقف %d مگابایت)." % MAX_UPLOAD_MB)
            handle.write(chunk)
    if written == 0:
        target.unlink(missing_ok=True)
        raise HTTPException(400, "فایل خالی است.")
    return target


PRESET_ROOT = UPLOAD_ROOT / "presets"
PRESET_ROOT.mkdir(parents=True, exist_ok=True)


def client_preset_dir(owner: str) -> Path:
    """Where a visitor's generated signatures live.

    Not the shared preset directory the desktop app uses. On a machine with one
    user those are the same thing; behind a public link they are not. A
    signature built here is derived from somebody's voice and carries the name
    they typed, so writing it where every other visitor's menu is drawn from
    would put one person's material - and their chosen label - in front of
    strangers, and let two visitors overwrite each other by picking the same
    name.
    """
    safe = owner if re.fullmatch(r"[0-9a-f]{32}", owner or "") else "anonymous"
    d = PRESET_ROOT / safe
    d.mkdir(parents=True, exist_ok=True)
    return d


def client_presets(owner: str) -> List[str]:
    try:
        return sorted(f.stem for f in client_preset_dir(owner).glob("*.json"))
    except OSError:
        return []


def resolve_preset(owner: str, name: Optional[str]) -> Optional[str]:
    """A preset name from the browser, turned into something the engine takes.

    A visitor's own signature wins over a shipped one of the same name, and is
    passed as a full path so the engine loads it from their directory rather
    than looking it up in the shared one.
    """
    if not name:
        return None
    own = client_preset_dir(owner) / (Path(name).stem + ".json")
    return str(own) if own.exists() else name


def new_workdir() -> Path:
    d = UPLOAD_ROOT / uuid.uuid4().hex
    d.mkdir(parents=True, exist_ok=True)
    return d


def guard_quota(owner: str) -> None:
    if manager.live_for(owner) >= PER_CLIENT:
        raise HTTPException(
            429, "شما %d کار در حال اجرا دارید. تا پایان یکی از آن‌ها صبر کنید."
                 % PER_CLIENT)


def progress_for(job: Job):
    def report(fraction: float, message: str) -> None:
        job.progress = max(0.0, min(1.0, float(fraction)))
        msg = str(message)[:300]
        job.message = msg
        pct = int(job.progress * 100)
        job.add_log(f"[{pct:3d}%] {msg}")
    return report


# ---------------------------------------------------------------------------
# Runners. Each one is the engine call the desktop app makes, with the job's
# progress callback and cancel event wired in.
# ---------------------------------------------------------------------------
def _processor(payload: Dict[str, Any]) -> VoiceProcessor:
    return VoiceProcessor(preset_path=payload.get("preset") or None)


def run_master(job: Job) -> Path:
    p = job.payload
    out = job.workdir / (p["stem"] + "_Mastered")
    job.add_log(f"مسترینگ فایل: {p['stem']}")
    job.add_log(f"هدف بلندی: {p['lufs']:.1f} LUFS | پیک: {p['tp']:.1f} dBTP")
    processor = _processor(p)
    for warning in processor.preset_warnings:
        job.add_log(f"هشدار پریست: {warning}")
    return processor.process_file(
        p["source"], output_path=str(out),
        target_lufs=p["lufs"], target_tp=p["tp"], target_lra=p["lra"],
        mono_lufs=p.get("mono_lufs"), character=p.get("character"),
        output_format=p.get("format", "wav"),
        remove_silence=p.get("remove_silence", False),
        denoise=p.get("denoise", False), verify_output=False,
        progress_callback=progress_for(job), cancel=job.cancel_event)


def run_video(job: Job) -> Path:
    p = job.payload
    out = job.workdir / (p["stem"] + "_Retouched" + Path(p["source"]).suffix)
    job.add_log(f"شروع روتوش صدای ویدیو: {p['stem']}")
    return _processor(p).process_video(
        p["source"], output_path=str(out),
        target_lufs=p["lufs"], target_tp=p["tp"], target_lra=p["lra"],
        mono_lufs=p.get("mono_lufs"), character=p.get("character"),
        remove_silence=p.get("remove_silence", False),
        denoise=p.get("denoise", False), bgm_path=p.get("bgm"),
        bgm_volume=p.get("bgm_volume", -22.0),
        bgm_ducking_db=p.get("duck_db", 14.0),
        progress_callback=progress_for(job), cancel=job.cancel_event)


def run_ducking(job: Job) -> Path:
    """Master the voice, then mix the music under it."""
    p = job.payload
    report = progress_for(job)
    out = job.workdir / (p["stem"] + "_Podcast.wav")
    processor = _processor(p)

    source = p["source"]
    staged: Optional[Path] = None
    try:
        if p.get("master_first", True):
            staged = job.workdir / "voice_mastered.wav"
            job.add_log("مرحله ۱: مسترینگ صدای گوینده...")
            processor.process_file(
                input_path=source, output_path=str(staged),
                target_lufs=p["lufs"], target_tp=p["tp"], target_lra=p["lra"],
                mono_lufs=p.get("mono_lufs"), output_format="wav",
                verify_output=False,
                progress_callback=lambda f, m: report(f * 0.7, m),
                cancel=job.cancel_event)
            source = str(staged)
        job.add_log("مرحله ۲: میکس موزیک با داکینگ ساید‌چین هوشمند...")
        report(0.8, "میکس موزیک با داکینگ ساید‌چین")
        return processor.mix_with_ducking(
            voice_wav=source, bgm_audio_path=p["bgm"], output_path=str(out),
            bgm_level_db=p.get("bgm_volume", -22.0),
            ducking_depth_db=p.get("duck_db", 14.0), cancel=job.cancel_event)
    finally:
        if staged is not None:
            staged.unlink(missing_ok=True)


def run_convert(job: Job) -> Path:
    p = job.payload
    fmt = p["target_format"]
    out = job.workdir / (p["stem"] + "_Converted." + fmt)
    job.add_log(f"تبدیل فرمت به {fmt.upper()} (بیت‌ریت: {p.get('bitrate')}, سمپل‌ریت: {p.get('sample_rate')})")
    job.message = "در حال تبدیل"
    job.progress = 0.35
    return _processor(p).convert_media(
        p["source"], str(out), target_format=fmt,
        sample_rate=p.get("sample_rate", 48000),
        bitrate=p.get("bitrate", "320k"), cancel=job.cancel_event)


def run_analyze(job: Job) -> Path:
    import json
    p = job.payload
    job.message = "در حال تحلیل صدا"
    job.progress = 0.3
    job.add_log("تحلیل آکوستیک، فرکانسی و داینامیک...")
    report = VoiceAnalyzer.analyze_audio(p["source"])
    job.progress = 0.9
    f0 = report.get("pitch", {}).get("f0_median_hz", 0)
    job.add_log(f"فرکانس پایه استخراج‌شده: {f0:.1f} Hz")
    out = job.workdir / (p["stem"] + "_Analysis.json")
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    return out


def run_wizard(job: Job) -> Path:
    import json
    p = job.payload
    report = progress_for(job)
    source = p["source"]
    name = p.get("name") or "analyzed_voice"
    make_preset = bool(p.get("make_preset", False))

    report(0.15, "تحلیل آکوستیک روی نمونه‌ی صوتی...")
    report_data = VoiceAnalyzer.analyze_audio(source)
    report(0.75, "استخراج مشخصات فرکانسی و فرمانت‌ها...")

    f0 = report_data.get("pitch", {}).get("f0_median_hz", 0)
    lufs = report_data.get("loudness", {}).get("integrated_lufs", 0)
    job.add_log(f"فرکانس پایه (F0): {f0:.1f} Hz")
    job.add_log(f"تراز بلندی: {lufs:.1f} LUFS")

    if make_preset and name:
        preset = VoiceAnalyzer.build_preset_from_analysis(report_data, name)
        try:
            dest_preset = client_preset_dir(job.owner) / f"{name}.json"
            dest_preset.write_text(json.dumps(preset, indent=2, ensure_ascii=False),
                                   encoding="utf-8")
            job.add_log(f"پریست ذخیره شد و در منوی امضای شما ظاهر می‌شود: {dest_preset.name}")
        except OSError as exc:
            job.add_log(f"ذخیره‌ی پریست ممکن نشد: {exc}")
        out = job.workdir / f"{name}.json"
        out.write_text(json.dumps(preset, ensure_ascii=False, indent=2), encoding="utf-8")
        report(1.0, f"پریست «{name}» ساخته شد")
    else:
        out = job.workdir / (p["stem"] + "_Analysis.json")
        out.write_text(json.dumps(report_data, ensure_ascii=False, indent=2), encoding="utf-8")
        report(1.0, "تحلیل کامل شد")
    return out


def run_reference_match(job: Job) -> Path:
    import json
    p = job.payload
    report = progress_for(job)
    source = p["source"]
    reference = p["reference"]
    name = p.get("name") or "matched_reference"
    strength = float(p.get("strength", 0.8))

    report(0.15, "اندازه‌گیری تعادل تُنال هر دو فایل...")
    before = ReferenceMatcher.distance(source, reference)
    report(0.45, f"فاصله‌ی تُنال فعلی: {before:.2f} dB")
    job.add_log(f"فاصله‌ی طیفی قبل از تطبیق: {before:.2f} dB")

    preset = ReferenceMatcher.build_preset(
        source=source, reference=reference, name=name, strength=strength)

    bands = preset.get("match_layer", [])
    report(0.85, f"{len(bands)} باند فیلتر محاسبه شد")
    job.add_log(f"محاسبه‌ی منحنی اکولایزر تطبیقی ({len(bands)} باند):")
    for band in bands:
        job.add_log(f"      {band['freq']:>7.1f} Hz   {band['gain']:+6.2f} dB")

    try:
        dest_preset = client_preset_dir(job.owner) / f"{name}.json"
        dest_preset.write_text(json.dumps(preset, indent=2, ensure_ascii=False),
                               encoding="utf-8")
        job.add_log(f"پریست ذخیره شد و در منوی امضای شما ظاهر می‌شود: {dest_preset.name}")
    except OSError as exc:
        job.add_log(f"ذخیره‌ی پریست ممکن نشد: {exc}")

    out = job.workdir / f"{name}.json"
    out.write_text(json.dumps(preset, ensure_ascii=False, indent=2), encoding="utf-8")
    report(1.0, f"پریست تطبیق «{name}» ساخته شد")
    return out


for _kind, _runner in (("master", run_master), ("video", run_video),
                       ("ducking", run_ducking), ("convert", run_convert),
                       ("analyze", run_analyze), ("wizard", run_wizard),
                       ("reference_match", run_reference_match)):
    manager.register(_kind, _runner)


# ---------------------------------------------------------------------------
# Errors: the engine's messages are written for the person holding the file,
# so they are passed through rather than replaced with a status code.
# ---------------------------------------------------------------------------
@app.exception_handler(TopVoiceError)
async def topvoice_error(_request: Request, exc: TopVoiceError) -> JSONResponse:
    return JSONResponse({"detail": str(exc)}, status_code=400)


# ---------------------------------------------------------------------------
# What the interface needs in order to draw itself
# ---------------------------------------------------------------------------
@app.get("/api/config")
def config(response: Response,
           tv_client: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    owner = client_id(response, tv_client)
    try:
        ensure_ffmpeg()
        ffmpeg_ok, ffmpeg_note = True, ""
    except TopVoiceError as exc:
        ffmpeg_ok, ffmpeg_note = False, str(exc)

    platforms = []
    for name, preset in PLATFORM_PRESETS.items():
        platforms.append({
            "id": name,
            "lufs": preset["target_lufs"], "tp": preset["target_tp"],
            "lra": preset["target_lra"], "mono_lufs": preset.get("mono_lufs"),
            "authority": preset.get("authority", ""),
            "desc": preset.get("desc", ""),
            "signature": preset.get("signature", ""),
            "signature_reason": preset.get("signature_reason", ""),
        })

    characters = []
    for name in available_characters():
        spec = load_character(name)
        characters.append({
            "id": name, "name": spec.get("name_fa", name),
            "category": spec.get("category", ""), "kind": spec.get("kind", ""),
            "note": spec.get("note_fa", ""),
        })

    return {
        "version": APP_VERSION,
        "ffmpeg": {"ok": ffmpeg_ok, "note": ffmpeg_note},
        "platforms": platforms,
        "characters": characters,
        "presets": available_presets() + client_presets(owner),
        "own_presets": client_presets(owner),
        "profile_labels": PROFILE_LABELS,
        "formats": writable_formats(),
        "limits": {"max_upload_mb": MAX_UPLOAD_MB, "per_client": PER_CLIENT,
                   "retain_minutes": RETAIN_MINUTES},
        "queue": manager.stats(),
    }


# ---------------------------------------------------------------------------
# Submitting work
# ---------------------------------------------------------------------------
def _targets(platform: Optional[str], lufs: Optional[float], tp: Optional[float],
             lra: Optional[float]) -> Dict[str, Any]:
    """Platform choice sets the numbers; explicit values override it."""
    preset = PLATFORM_PRESETS.get(platform or "", {})
    return {
        "lufs": float(lufs if lufs is not None else preset.get("target_lufs", -16.0)),
        "tp": float(tp if tp is not None else preset.get("target_tp", -1.0)),
        "lra": float(lra if lra is not None else preset.get("target_lra", 7.0)),
        "mono_lufs": preset.get("mono_lufs"),
    }


@app.post("/api/master")
async def submit_master(
    response: Response,
    file: UploadFile = File(...),
    platform: Optional[str] = Form(None),
    preset: Optional[str] = Form(None),
    character: Optional[str] = Form(None),
    output_format: str = Form("wav"),
    remove_silence: bool = Form(False),
    denoise: bool = Form(False),
    target_lufs: Optional[float] = Form(None),
    target_tp: Optional[float] = Form(None),
    target_lra: Optional[float] = Form(None),
    tv_client: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    owner = client_id(response, tv_client)
    guard_quota(owner)
    workdir = new_workdir()
    try:
        source = await store_upload(file, workdir, "source")
        payload = {"source": str(source), "stem": safe_stem(file.filename),
                   "preset": resolve_preset(owner, preset),
                   "character": character or None,
                   "format": output_format if output_format in ("wav", "mp3", "both") else "wav",
                   "remove_silence": remove_silence, "denoise": denoise}
        payload.update(_targets(platform, target_lufs, target_tp, target_lra))
        job = manager.submit("master", owner, payload, workdir)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    return job.public()


@app.post("/api/video")
async def submit_video(
    response: Response,
    file: UploadFile = File(...),
    bgm: Optional[UploadFile] = File(None),
    platform: Optional[str] = Form(None),
    preset: Optional[str] = Form(None),
    character: Optional[str] = Form(None),
    remove_silence: bool = Form(False),
    denoise: bool = Form(False),
    bgm_volume: float = Form(-22.0),
    duck_db: float = Form(14.0),
    tv_client: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    owner = client_id(response, tv_client)
    guard_quota(owner)
    workdir = new_workdir()
    try:
        if Path(file.filename or "").suffix.lower() not in VIDEO_EXT:
            raise HTTPException(415, "برای این بخش فایل ویدیویی لازم است.")
        source = await store_upload(file, workdir, "source")
        payload = {"source": str(source), "stem": safe_stem(file.filename),
                   "preset": resolve_preset(owner, preset),
                   "character": character or None,
                   "remove_silence": remove_silence, "denoise": denoise,
                   "bgm_volume": float(bgm_volume), "duck_db": float(duck_db)}
        if bgm is not None and bgm.filename:
            payload["bgm"] = str(await store_upload(bgm, workdir, "bgm"))
        payload.update(_targets(platform, None, None, None))
        job = manager.submit("video", owner, payload, workdir)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    return job.public()


@app.post("/api/ducking")
async def submit_ducking(
    response: Response,
    file: UploadFile = File(...),
    bgm: UploadFile = File(...),
    platform: Optional[str] = Form(None),
    preset: Optional[str] = Form(None),
    bgm_volume: float = Form(-22.0),
    duck_db: float = Form(14.0),
    master_first: bool = Form(True),
    tv_client: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    owner = client_id(response, tv_client)
    guard_quota(owner)
    workdir = new_workdir()
    try:
        source = await store_upload(file, workdir, "voice")
        music = await store_upload(bgm, workdir, "bgm")
        payload = {"source": str(source), "bgm": str(music),
                   "stem": safe_stem(file.filename),
                   "preset": resolve_preset(owner, preset),
                   "bgm_volume": float(bgm_volume), "duck_db": float(duck_db),
                   "master_first": master_first}
        payload.update(_targets(platform, None, None, None))
        job = manager.submit("ducking", owner, payload, workdir)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    return job.public()


@app.post("/api/convert")
async def submit_convert(
    response: Response,
    file: UploadFile = File(...),
    target_format: str = Form("mp3"),
    sample_rate: int = Form(48000),
    bitrate: str = Form("320k"),
    tv_client: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    owner = client_id(response, tv_client)
    guard_quota(owner)
    fmt = (target_format or "").lower().strip()
    if fmt not in CONVERTER_CODECS:
        raise HTTPException(400, "فرمت «%s» پشتیبانی نمی‌شود." % target_format)
    workdir = new_workdir()
    try:
        source = await store_upload(file, workdir, "source")
        job = manager.submit("convert", owner, {
            "source": str(source), "stem": safe_stem(file.filename),
            "target_format": fmt, "sample_rate": int(sample_rate),
            "bitrate": str(bitrate)}, workdir)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    return job.public()


@app.post("/api/analyze")
async def submit_analyze(
    response: Response,
    file: UploadFile = File(...),
    tv_client: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    owner = client_id(response, tv_client)
    guard_quota(owner)
    workdir = new_workdir()
    try:
        source = await store_upload(file, workdir, "source")
        job = manager.submit("analyze", owner, {
            "source": str(source), "stem": safe_stem(file.filename)}, workdir)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    return job.public()


@app.post("/api/wizard")
async def submit_wizard(
    response: Response,
    file: UploadFile = File(...),
    name: Optional[str] = Form(None),
    make_preset: bool = Form(False),
    tv_client: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    owner = client_id(response, tv_client)
    guard_quota(owner)
    workdir = new_workdir()
    try:
        source = await store_upload(file, workdir, "source")
        preset_name = safe_stem(name or "custom_voice")
        job = manager.submit("wizard", owner, {
            "source": str(source), "stem": safe_stem(file.filename),
            "name": preset_name, "make_preset": make_preset}, workdir)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    return job.public()


@app.post("/api/reference-match")
async def submit_reference_match(
    response: Response,
    file: UploadFile = File(...),
    reference: UploadFile = File(...),
    name: Optional[str] = Form(None),
    strength: float = Form(80.0),
    tv_client: Optional[str] = Cookie(default=None),
) -> Dict[str, Any]:
    owner = client_id(response, tv_client)
    guard_quota(owner)
    workdir = new_workdir()
    try:
        source = await store_upload(file, workdir, "source")
        ref = await store_upload(reference, workdir, "reference")
        preset_name = safe_stem(name or "matched_reference")
        raw_str = float(strength)
        norm_str = raw_str / 100.0 if raw_str > 1.0 else raw_str
        job = manager.submit("reference_match", owner, {
            "source": str(source), "reference": str(ref),
            "stem": safe_stem(file.filename), "name": preset_name,
            "strength": max(0.1, min(1.0, norm_str))}, workdir)
    except Exception:
        shutil.rmtree(workdir, ignore_errors=True)
        raise
    return job.public()


@app.post("/api/probe")
async def probe_endpoint(file: UploadFile = File(...)) -> Dict[str, Any]:
    workdir = new_workdir()
    try:
        source = await store_upload(file, workdir, "probe_sample")
        info = probe_media(source)
        duration_sec = info.get("duration") or 0.0
        mins = int(duration_sec // 60)
        secs = int(duration_sec % 60)
        dur_str = f"{mins:02d}:{secs:02d}"

        rate = info.get("sample_rate") or "?"
        channels = info.get("channels") or "?"
        codec = info.get("audio_codec") or "?"
        video_codec = info.get("video_codec")

        text = f"{dur_str}   ·   {rate} Hz   ·   {channels} ch   ·   {codec}"
        if video_codec:
            text += f"   ·   video: {video_codec}"
        if not info.get("has_audio"):
            text = "این فایل تراک صوتی ندارد"

        return {
            "ok": True,
            "has_audio": bool(info.get("has_audio", False)),
            "duration": duration_sec,
            "duration_str": dur_str,
            "sample_rate": rate,
            "channels": channels,
            "audio_codec": codec,
            "video_codec": video_codec,
            "text": text,
        }
    except Exception as exc:
        return {"ok": False, "error": str(exc), "text": f"خطا در خواندن فایل: {exc}"}
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Following and collecting work
# ---------------------------------------------------------------------------
def owned_job(job_id: str, owner: str) -> Job:
    """A job id in a URL is not authorisation; the cookie that made it is.

    The same not-found answer is given for a job that does not exist and for
    one belonging to somebody else, so the endpoint cannot be used to discover
    that an id is real.
    """
    job = manager.get(job_id)
    if job is None or job.owner != owner:
        raise HTTPException(404, "این کار پیدا نشد یا منقضی شده است.")
    return job


@app.get("/api/job/{job_id}")
def job_state(job_id: str, response: Response,
              tv_client: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    owner = client_id(response, tv_client)
    return owned_job(job_id, owner).public()


@app.post("/api/job/{job_id}/cancel")
def job_cancel(job_id: str, response: Response,
               tv_client: Optional[str] = Cookie(default=None)) -> Dict[str, Any]:
    owner = client_id(response, tv_client)
    owned_job(job_id, owner)
    manager.cancel(job_id, owner)
    return owned_job(job_id, owner).public()


@app.get("/api/result/{job_id}")
def job_result(job_id: str, response: Response,
               tv_client: Optional[str] = Cookie(default=None)) -> FileResponse:
    owner = client_id(response, tv_client)
    job = owned_job(job_id, owner)
    if job.state is not State.DONE or not job.result or not job.result.exists():
        raise HTTPException(409, "خروجی این کار هنوز آماده نیست.")
    return FileResponse(str(job.result), filename=job.result_name,
                        media_type="application/octet-stream")


def ffmpeg_capabilities() -> Dict[str, Any]:
    """What this deployment's FFmpeg can actually do.

    Installing the rubberband and soxr *packages* does not mean the FFmpeg
    beside them was compiled against either one, and the difference is
    invisible until a render behaves differently from the machine it was
    tested on. The engine adapts on its own, so nothing breaks - but which
    path it took should be readable from outside the container rather than
    inferred from the base image.
    """
    from voice_signature_engine import (CharacterBuilder, available_filters,
                                        has_soxr, load_character,
                                        missing_filters)
    # Which characters this build can actually render, and what each one is
    # short of. "The characters do not work" is otherwise unanswerable from
    # outside the machine.
    broken: Dict[str, List[str]] = {}
    for name in available_characters():
        try:
            graph = CharacterBuilder.build(load_character(name))
        except TopVoiceError:
            continue
        absent = missing_filters(graph)
        if absent:
            broken[name] = absent
    return {
        "soxr": has_soxr(),
        "filters_probed": len(available_filters()),
        "characters_total": len(available_characters()),
        "characters_broken": broken,
        "formats": writable_formats(),
    }


@app.get("/api/health")
def health() -> Dict[str, Any]:
    try:
        ensure_ffmpeg()
        ffmpeg_ok = True
        caps = ffmpeg_capabilities()
    except TopVoiceError:
        ffmpeg_ok = False
        caps = {}
    return {"ok": ffmpeg_ok, "version": APP_VERSION,
            "ffmpeg": caps, "queue": manager.stats()}


# ---------------------------------------------------------------------------
# The interface itself
# ---------------------------------------------------------------------------
INDEX = Path(__file__).resolve().parent / "static" / "index.html"


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    if not INDEX.exists():
        return HTMLResponse("<h1>TOPVOICE AI</h1><p>رابط کاربری پیدا نشد.</p>",
                            status_code=500)
    return HTMLResponse(INDEX.read_text(encoding="utf-8"))


@app.on_event("shutdown")
def _shutdown() -> None:
    manager.shutdown()


def main() -> int:
    import uvicorn
    host = os.environ.get("TOPVOICE_HOST", "127.0.0.1")
    port = _int_env("TOPVOICE_PORT", 8000)
    print("TOPVOICE AI %s" % APP_VERSION)
    print("  workers        %d" % WORKERS)
    print("  upload cap     %d MB" % MAX_UPLOAD_MB)
    print("  per visitor    %d concurrent jobs" % PER_CLIENT)
    print("  files deleted  after %d minutes" % RETAIN_MINUTES)
    print("  http://%s:%d" % (host, port))
    uvicorn.run(app, host=host, port=port, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
