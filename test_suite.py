#!/usr/bin/env python3
"""
================================================================================
 TOPVOICE AI - verification suite

 These tests assert on the *rendered output*, not on whether a file appeared.
 Every regression they cover was a real defect that an existence check missed:
 output landing at 192 kHz, a second output format leaving the chain
 unprocessed, a ducking mix losing 6 dB, loudnorm silently falling back to its
 dynamic mode, a mistyped preset name resolving to a different voice.

 ساخته شده توسط تیم اوراتوس
================================================================================
"""
from __future__ import annotations

import json
import shutil
import struct
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

import librosa
import numpy as np
import scipy.signal as sig
import soundfile as sf

from voice_signature_engine import (
    CONVERTER_CODECS, DEFAULT_PRESET_DIR, DEFAULT_SIGNATURE,
    OUTPUT_SAMPLE_RATE, PLATFORM_PRESETS,
    FFmpegError, PresetNotFoundError, TopVoiceError,
    CharacterBuilder, FiltergraphBuilder, ReferenceMatcher, VoiceAnalyzer,
    VoiceProcessor,
    WatchFolderDaemon, available_characters, load_character,
    available_presets, ensure_ffmpeg, measure_loudness, platform_target,
    probe_media, run_ffmpeg,
)

SR = OUTPUT_SAMPLE_RATE


def speech_like(seconds: float = 6.0, gaps: bool = False) -> np.ndarray:
    """
    A voice-shaped test signal.

    A bare sine is useless here: the de-esser, compressor and sidechain detector
    all key off broadband energy and short-term dynamics, so a pure tone leaves
    most of the chain untested. This has a 130 Hz fundamental, harmonics through
    the articulation band, a sibilance burst and a syllabic envelope.
    """
    t = np.linspace(0, seconds, int(SR * seconds), endpoint=False)
    signal = sum(a * np.sin(2 * np.pi * f * t)
                 for f, a in ((130, 0.45), (260, 0.22), (390, 0.12),
                              (1200, 0.07), (2400, 0.05), (3600, 0.03)))
    rng = np.random.default_rng(7)
    sibilance = rng.normal(0, 1, t.size)
    b, a = sig.butter(4, [5000 / (SR / 2), 9000 / (SR / 2)], btype="band")
    signal += 0.04 * sig.lfilter(b, a, sibilance)
    signal *= 0.55 + 0.45 * np.abs(np.sin(2 * np.pi * 3.1 * t))     # syllables
    if gaps:
        for start, end in ((2.0, 3.4), (4.4, 5.6)):
            signal[int(start * SR):int(end * SR)] = 0.0
    return (signal / (np.max(np.abs(signal)) + 1e-9) * 0.5).astype(np.float32)


def band_energy_db(data: np.ndarray, rate: int, low: float, high: float) -> float:
    freqs, psd = sig.welch(data, rate, nperseg=min(8192, max(256, data.size)))
    mask = (freqs >= low) & (freqs <= high)
    return float(10 * np.log10(psd[mask].sum() + 1e-20))


class TopVoiceTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls) -> None:
        ensure_ffmpeg()
        cls.dir = Path(tempfile.mkdtemp(prefix="topvoice_test_"))

        cls.voice = cls.dir / "voice.wav"
        sf.write(str(cls.voice), speech_like(6.0), SR)

        cls.voice_gaps = cls.dir / "voice_gaps.wav"
        sf.write(str(cls.voice_gaps), speech_like(8.0, gaps=True), SR)

        cls.music = cls.dir / "music.wav"
        t = np.linspace(0, 8.0, int(SR * 8), endpoint=False)
        sf.write(str(cls.music), (0.4 * np.sin(2 * np.pi * 880 * t)).astype(np.float32), SR)

        cls.video = cls.dir / "clip.mp4"
        run_ffmpeg(["-f", "lavfi", "-i", "testsrc=duration=5:size=320x180:rate=15",
                    "-i", str(cls.voice), "-map", "0:v", "-map", "1:a",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-t", "5", str(cls.video)])

        cls.silent_video = cls.dir / "silent.mp4"
        run_ffmpeg(["-f", "lavfi", "-i", "testsrc=duration=2:size=320x180:rate=15",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-t", "2", str(cls.silent_video)])

        # Four blocks at very different levels: a ~20 LU range for the tests
        # that check the loudness-range target actually does something.
        wide = speech_like(16.0)
        for (lo, hi), gain in (((0, 4), 1.0), ((4, 8), 0.10), ((8, 12), 0.9), ((12, 16), 0.05)):
            wide[int(lo * SR):int(hi * SR)] *= gain
        cls.wide = cls.dir / "wide.wav"
        sf.write(str(cls.wide), wide, SR)
        cls.wide_stereo = cls.dir / "wide_stereo.wav"
        sf.write(str(cls.wide_stereo), np.column_stack([wide, wide]), SR)

        cls.proc = VoiceProcessor(preset_path="my_voice_signature")

    @classmethod
    def tearDownClass(cls) -> None:
        shutil.rmtree(cls.dir, ignore_errors=True)

    def out(self, name: str) -> Path:
        return self.dir / name

    # -- analysis ---------------------------------------------------------
    def test_01_analyzer_reports_real_measurements(self):
        report = VoiceAnalyzer.analyze_audio(str(self.voice))
        self.assertTrue(report["pitch"]["voiced_detected"])
        self.assertAlmostEqual(report["pitch"]["f0_median_hz"], 130.0, delta=12.0)
        self.assertGreater(report["dynamics"]["integrated_lufs"], -60.0)
        self.assertIn("presence_1500_4000hz", report["spectral_distribution_pct"])

    def test_02_analyzer_survives_high_sample_rates(self):
        """librosa.yin's default frame cannot resolve 55 Hz at 192 kHz."""
        hi = self.out("hi_rate.wav")
        run_ffmpeg(["-i", str(self.voice), "-ar", "192000", "-c:a", "pcm_s16le", str(hi)])
        self.assertEqual(probe_media(hi)["sample_rate"], 192000)
        report = VoiceAnalyzer.analyze_audio(str(hi))          # used to raise ParameterError
        self.assertTrue(report["pitch"]["voiced_detected"])

    def test_03_analyzer_rejects_a_file_with_no_audio(self):
        with self.assertRaises(TopVoiceError):
            VoiceAnalyzer.analyze_audio(str(self.silent_video))

    # -- presets ----------------------------------------------------------
    def test_04_unknown_preset_raises_instead_of_substituting(self):
        with self.assertRaises(PresetNotFoundError):
            VoiceProcessor.resolve_preset_path("signature_that_does_not_exist")
        self.assertEqual(
            VoiceProcessor.resolve_preset_path("b").name, "signature_b_modern_presence.json")
        self.assertTrue(available_presets())

    def test_05_preset_validation_flags_a_presence_band_in_the_bass(self):
        preset = json.loads((DEFAULT_PRESET_DIR / "my_voice_signature.json").read_text(encoding="utf-8"))
        preset["voice_identity_layer"]["presence_formant3_freq_hz"] = 220.0
        self.assertTrue(FiltergraphBuilder.validate_preset(preset))
        preset["voice_identity_layer"]["presence_formant3_freq_hz"] = 2400.0
        self.assertFalse(FiltergraphBuilder.validate_preset(preset))

    def test_06_filtergraph_is_accepted_by_ffmpeg(self):
        """Substring checks pass on graphs ffmpeg would reject; this does not."""
        preset = json.loads((DEFAULT_PRESET_DIR / "my_voice_signature.json").read_text(encoding="utf-8"))
        for silence in (False, True):
            for denoise in (False, True):
                graph = FiltergraphBuilder.build_filtergraph(
                    preset, remove_silence=silence, denoise=denoise)
                run_ffmpeg(["-f", "lavfi", "-i", f"anullsrc=r={SR}:cl=mono",
                            "-af", graph, "-t", "0.3", "-f", "null", "-"])
        graph = FiltergraphBuilder.build_filtergraph(preset)
        self.assertIn("acompressor=", graph)
        self.assertNotIn("silenceremove=", graph)

    # -- mastering --------------------------------------------------------
    def test_07_output_holds_the_delivery_sample_rate(self):
        """loudnorm's dynamic fallback emits 192 kHz unless the rate is re-pinned."""
        result = self.proc.process_file(
            str(self.voice), output_path=str(self.out("rate.wav")),
            target_lufs=-15.0, target_tp=-1.5, output_format="both")
        for suffix in (".wav", ".mp3"):
            self.assertEqual(probe_media(result.with_suffix(suffix))["sample_rate"], SR,
                             f"{suffix} left the delivery sample rate")

    def test_08_every_requested_format_is_actually_processed(self):
        """'-af' binds to the first output only; a second file came out raw."""
        result = self.proc.process_file(
            str(self.voice), output_path=str(self.out("fmt.wav")),
            target_lufs=-15.0, target_tp=-1.5, output_format="both")
        wav = measure_loudness(result.with_suffix(".wav"))["integrated_lufs"]
        mp3 = measure_loudness(result.with_suffix(".mp3"))["integrated_lufs"]
        self.assertAlmostEqual(wav, -15.0, delta=0.5)
        self.assertAlmostEqual(mp3, wav, delta=0.6)

    def test_09_loudness_and_true_peak_both_meet_target(self):
        for target_lufs, target_tp in ((-15.0, -1.5), (-16.0, -1.0), (-23.0, -1.0)):
            with self.subTest(lufs=target_lufs, tp=target_tp):
                result = self.proc.process_file(
                    str(self.voice), output_path=str(self.out(f"t{target_lufs}.wav")),
                    target_lufs=target_lufs, target_tp=target_tp, output_format="wav")
                measured = measure_loudness(result)
                self.assertAlmostEqual(measured["integrated_lufs"], target_lufs, delta=0.5)
                # True peak is the safety parameter and was never asserted before.
                self.assertLessEqual(measured["true_peak_dbtp"], target_tp + 0.3)

    def test_10_mp3_only_returns_the_file_it_wrote(self):
        result = self.proc.process_file(
            str(self.voice), output_path=str(self.out("only.wav")),
            output_format="mp3", verify_output=False)
        self.assertEqual(result.suffix, ".mp3")
        self.assertTrue(result.exists())
        self.assertFalse(result.with_suffix(".wav").exists())

    def test_11_invalid_output_format_is_rejected(self):
        with self.assertRaises(ValueError):
            self.proc.process_file(str(self.voice), output_path=str(self.out("x.wav")),
                                   output_format="aiff")

    def test_12_silence_removal_shortens_audio(self):
        kept = self.proc.process_file(
            str(self.voice_gaps), output_path=str(self.out("keep.wav")),
            output_format="wav", remove_silence=False, verify_output=False)
        cut = self.proc.process_file(
            str(self.voice_gaps), output_path=str(self.out("cut.wav")),
            output_format="wav", remove_silence=True, silence_dur=0.2,
            silence_thresh=-45.0, verify_output=False)
        # silenceremove leaves `stop_duration` of every gap in place, so the
        # 2.6 s of inserted silence should shrink to roughly 0.4 s.
        self.assertLess(probe_media(cut)["duration"], probe_media(kept)["duration"] - 1.5)

    # -- ducking ----------------------------------------------------------
    def test_13_ducking_mix_keeps_the_voice_level(self):
        """amix scales inputs by 1/n by default, costing the voice a flat 6 dB."""
        mastered = self.proc.process_file(
            str(self.voice), output_path=str(self.out("duck_voice.wav")),
            target_lufs=-16.0, target_tp=-1.0, output_format="wav", verify_output=False)
        mixed = self.proc.mix_with_ducking(
            str(mastered), str(self.music), str(self.out("mixed.wav")),
            bgm_level_db=-24.0, ducking_depth_db=12.0)
        before = measure_loudness(mastered)["integrated_lufs"]
        after = measure_loudness(mixed)["integrated_lufs"]
        self.assertAlmostEqual(after, before, delta=1.5)
        self.assertLessEqual(measure_loudness(mixed)["true_peak_dbtp"], 0.0)

    def test_14_ducking_depth_is_expressed_in_real_decibels(self):
        """A fixed threshold above speech level ducked by nothing at all."""
        for requested in (6.0, 15.0):
            with self.subTest(depth=requested):
                mixed = self.proc.mix_with_ducking(
                    str(self.voice_gaps), str(self.music), str(self.out(f"d{requested}.wav")),
                    bgm_level_db=-16.0, ducking_depth_db=requested)
                data, rate = sf.read(str(mixed), dtype="float32")
                data = data if data.ndim == 1 else data.mean(axis=1)
                talk = band_energy_db(data[int(0.4 * rate):int(1.8 * rate)], rate, 855, 905)
                quiet = band_energy_db(data[int(2.3 * rate):int(3.2 * rate)], rate, 855, 905)
                self.assertAlmostEqual(quiet - talk, requested, delta=3.0)

    # -- video ------------------------------------------------------------
    def test_15_video_keeps_its_picture_stream_untouched(self):
        source = probe_media(self.video)
        result = self.proc.process_video(
            str(self.video), output_path=str(self.out("v.mp4")),
            target_lufs=-15.0, target_tp=-1.5)
        out = probe_media(result)
        self.assertEqual(out["video_codec"], source["video_codec"])
        self.assertAlmostEqual(out["duration"], source["duration"], delta=0.5)
        self.assertAlmostEqual(measure_loudness(result)["integrated_lufs"], -15.0, delta=1.0)

    def test_16_webm_gets_a_codec_its_container_accepts(self):
        """WebM rejects AAC; the mux produced an empty file and a late failure."""
        webm = self.out("in.webm")
        run_ffmpeg(["-f", "lavfi", "-i", "testsrc=duration=3:size=320x180:rate=15",
                    "-i", str(self.voice), "-map", "0:v", "-map", "1:a",
                    "-c:v", "libvpx-vp9", "-b:v", "200k", "-c:a", "libopus",
                    "-t", "3", str(webm)])
        result = self.proc.process_video(str(webm), output_path=str(self.out("out.webm")))
        info = probe_media(result)
        self.assertEqual(info["audio_codec"], "opus")
        self.assertTrue(info["has_video"])

    def test_17_video_without_audio_gives_a_clear_error(self):
        with self.assertRaises(TopVoiceError) as ctx:
            self.proc.process_video(str(self.silent_video), output_path=str(self.out("n.mp4")))
        self.assertIn("صوتی", str(ctx.exception))

    def test_18_video_silence_removal_cuts_picture_and_sound_together(self):
        """The flag used to be accepted and silently discarded."""
        gap_video = self.out("gap.mp4")
        run_ffmpeg(["-f", "lavfi", "-i", "testsrc=duration=8:size=320x180:rate=15",
                    "-i", str(self.voice_gaps), "-map", "0:v", "-map", "1:a",
                    "-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac",
                    "-t", "8", str(gap_video)])
        result = self.proc.process_video(
            str(gap_video), output_path=str(self.out("gapcut.mp4")),
            remove_silence=True, silence_dur=0.6, silence_thresh=-40.0)
        info = probe_media(result)
        self.assertLess(info["duration"], probe_media(gap_video)["duration"] - 1.0)
        self.assertTrue(info["has_video"] and info["has_audio"])

    # -- converter --------------------------------------------------------
    def test_19_converter_produces_each_declared_format(self):
        """Every format this build *can* write, it writes correctly.

        A format whose encoder the build does not carry is a different
        question: it must be refused by name rather than attempted, and
        test_32d covers that. Homebrew's FFmpeg has no libvorbis, so asserting
        that ogg always appears would only assert that the tests were run on a
        machine with a full build.
        """
        import voice_signature_engine as engine
        produced = 0
        for fmt in sorted(CONVERTER_CODECS):
            codec = CONVERTER_CODECS[fmt][CONVERTER_CODECS[fmt].index("-c:a") + 1]
            with self.subTest(fmt=fmt):
                if codec not in engine.available_encoders():
                    with self.assertRaises(TopVoiceError):
                        self.proc.convert_media(
                            str(self.voice), str(self.out(f"c_{fmt}.{fmt}")),
                            target_format=fmt)
                    self.skipTest(f"this FFmpeg has no {codec}")
                result = self.proc.convert_media(
                    str(self.voice), str(self.out(f"c_{fmt}.{fmt}")), target_format=fmt)
                self.assertTrue(result.exists())
                self.assertGreater(result.stat().st_size, 1000)
                self.assertTrue(probe_media(result)["has_audio"])
                produced += 1
        # wav and flac need no external encoder, so these can never be skipped.
        self.assertGreaterEqual(produced, 2)

    def test_20_converter_rejects_unknown_formats_and_in_place_writes(self):
        with self.assertRaises(ValueError):
            self.proc.convert_media(str(self.voice), str(self.out("x.xyz")), target_format="xyz")
        with self.assertRaises(ValueError):
            self.proc.convert_media(str(self.voice), str(self.voice), target_format="wav")

    # -- platform delivery specs ------------------------------------------
    def test_23_every_platform_hits_its_loudness_and_peak_target(self):
        for name, spec in PLATFORM_PRESETS.items():
            with self.subTest(platform=name):
                result = self.proc.process_file(
                    str(self.wide_stereo), output_path=str(self.out(f"pl_{name[:6].strip()}.wav")),
                    target_lufs=spec["target_lufs"], target_tp=spec["target_tp"],
                    target_lra=spec["target_lra"], mono_lufs=spec["mono_lufs"],
                    output_format="wav", verify_output=False)
                measured = measure_loudness(result)
                self.assertAlmostEqual(measured["integrated_lufs"], spec["target_lufs"], delta=0.5)
                self.assertLessEqual(measured["true_peak_dbtp"], spec["target_tp"] + 0.3)

    def test_24_loudness_range_target_is_wired_through(self):
        """LRA was hard-coded to 7.0, so the control did nothing at all."""
        ranges = {}
        for lra in (3.0, 20.0):
            result = self.proc.process_file(
                str(self.wide), output_path=str(self.out(f"lra{lra}.wav")),
                target_lufs=-16.0, target_tp=-1.0, target_lra=lra,
                output_format="wav", verify_output=False)
            ranges[lra] = measure_loudness(result)["loudness_range"]
        # loudnorm treats LRA as a soft target, so this asserts the direction and
        # a meaningful gap rather than an exact figure.
        self.assertLess(ranges[3.0], ranges[20.0] - 1.5,
                        f"requesting a tighter range changed nothing: {ranges}")

    def test_25_mono_sources_get_the_published_mono_target(self):
        """Apple specifies -19 LUFS mono against -16 stereo; BS.1770 reads a
        mono file about 3 LU quieter than the same programme as dual mono."""
        spec = PLATFORM_PRESETS["Podcast (Apple)"]
        stereo = self.proc.process_file(
            str(self.wide_stereo), output_path=str(self.out("ap_st.wav")),
            target_lufs=spec["target_lufs"], target_tp=spec["target_tp"],
            target_lra=spec["target_lra"], mono_lufs=spec["mono_lufs"],
            output_format="wav", verify_output=False)
        mono = self.proc.process_file(
            str(self.wide), output_path=str(self.out("ap_mono.wav")),
            target_lufs=spec["target_lufs"], target_tp=spec["target_tp"],
            target_lra=spec["target_lra"], mono_lufs=spec["mono_lufs"],
            output_format="wav", verify_output=False)
        self.assertAlmostEqual(measure_loudness(stereo)["integrated_lufs"], -16.0, delta=0.5)
        self.assertAlmostEqual(measure_loudness(mono)["integrated_lufs"], -19.0, delta=0.5)
        self.assertEqual(platform_target(spec, 1), -19.0)
        self.assertEqual(platform_target(spec, 2), -16.0)

    def test_26_platform_table_is_internally_consistent(self):
        for name, spec in PLATFORM_PRESETS.items():
            with self.subTest(platform=name):
                for key in ("target_lufs", "mono_lufs", "target_tp", "target_lra",
                            "normalises", "authority", "source", "desc"):
                    self.assertIn(key, spec, f"{name} is missing {key}")
                self.assertIn(spec["authority"], ("published", "measured", "engineering"))
                self.assertLessEqual(spec["target_tp"], 0.0)
                self.assertGreater(spec["target_lra"], 0.0)
                # every figure shown to the user must say where it came from
                self.assertTrue(spec["source"].strip())

    def test_27_platform_signature_changes_the_tone(self):
        """Selecting a platform used to leave the spectrum bit-identical."""
        def tone(path):
            data, rate = sf.read(str(path), dtype="float32")
            data = data if data.ndim == 1 else data.mean(axis=1)
            data = data / (np.sqrt((data ** 2).mean()) + 1e-12)    # level out
            return (band_energy_db(data, rate, 2000, 3000),
                    band_energy_db(data, rate, 5000, 8000))

        rendered = {}
        for name in ("Podcast (Apple)", "Instagram / Reels / TikTok"):
            spec = PLATFORM_PRESETS[name]
            proc = VoiceProcessor(preset_path=spec["signature"])
            rendered[name] = tone(proc.process_file(
                str(self.voice), output_path=str(self.out(f"tone_{name[:5].strip()}.wav")),
                target_lufs=spec["target_lufs"], target_tp=spec["target_tp"],
                target_lra=spec["target_lra"], output_format="wav", verify_output=False))

        podcast_artic, podcast_bright = rendered["Podcast (Apple)"]
        mobile_artic, mobile_bright = rendered["Instagram / Reels / TikTok"]
        # The mobile signature is deliberately brighter and more articulate.
        self.assertGreater(mobile_artic - podcast_artic, 2.0)
        self.assertGreater(mobile_bright - podcast_bright, 2.0)

    def test_28_every_platform_names_a_signature_that_exists(self):
        for name, spec in PLATFORM_PRESETS.items():
            with self.subTest(platform=name):
                self.assertIn("signature", spec)
                self.assertIn("signature_reason", spec)
                self.assertTrue(spec["signature_reason"].strip())
                # must resolve, or the recommendation is a dead link
                VoiceProcessor.resolve_preset_path(spec["signature"])

    def test_29_the_personal_signature_is_the_default(self):
        """A voice identity is not something a dropdown should trade away."""
        self.assertEqual(DEFAULT_SIGNATURE, "my_voice_signature")
        # resolving with no argument must land on it
        self.assertEqual(VoiceProcessor.resolve_preset_path(None).stem, DEFAULT_SIGNATURE)
        self.assertEqual(VoiceProcessor(preset_path=None).preset_path.stem, DEFAULT_SIGNATURE)
        # and the platform table must not be able to change that by itself
        for name, spec in PLATFORM_PRESETS.items():
            with self.subTest(platform=name):
                self.assertIn("signature", spec)   # offered
                self.assertNotEqual(spec.get("force_signature"), True)

    # -- character voices -------------------------------------------------
    @staticmethod
    def _median_f0(path) -> float:
        data, rate = sf.read(str(path), dtype="float32")
        data = data if data.ndim == 1 else data.mean(axis=1)
        low = librosa.resample(data, orig_sr=rate, target_sr=16000)
        f0 = librosa.yin(low, fmin=45, fmax=900, sr=16000, frame_length=1024)
        f0 = f0[np.isfinite(f0)]
        f0 = f0[(f0 > 45) & (f0 < 900)]
        return float(np.median(f0)) if f0.size else 0.0

    def test_30_every_character_builds_a_chain_ffmpeg_accepts(self):
        """A preset is data; the builder is what turns it into a command line."""
        names = available_characters()
        self.assertGreaterEqual(len(names), 15)
        for name in names:
            with self.subTest(character=name):
                spec = load_character(name)
                self.assertFalse(CharacterBuilder.validate(spec))
                graph = CharacterBuilder.build(spec)
                run_ffmpeg(["-f", "lavfi", "-i", f"anullsrc=r={SR}:cl=mono",
                            "-af", graph, "-t", "0.3", "-f", "null", "-"])

    def test_31_character_presets_declare_what_they_are(self):
        """`kind` keeps a reproduction of a real signal path distinct from an
        effect, so nothing on screen implies a fidelity it does not have."""
        for name in available_characters():
            with self.subTest(character=name):
                spec = load_character(name)
                for key in ("id", "name_fa", "category", "kind", "note_fa"):
                    self.assertIn(key, spec, f"{name} is missing {key}")
                self.assertIn(spec["kind"], ("authentic", "effect"))
                self.assertTrue(spec["note_fa"].strip())
        self.assertTrue(any(load_character(n)["kind"] == "authentic"
                            for n in available_characters()))

    def test_32_pitch_characters_land_on_their_declared_interval(self):
        base = self._median_f0(self.voice)
        self.assertGreater(base, 0)
        for name in ("deep_trailer", "child", "titan", "chipmunk"):
            with self.subTest(character=name):
                spec = load_character(name)
                declared = float(spec["pitch_semitones"])
                result = self.proc.process_file(
                    str(self.voice), output_path=str(self.out(f"ch_{name}.wav")),
                    target_lufs=-16.0, target_tp=-1.0, character=name,
                    output_format="wav", verify_output=False)
                shifted = 12 * np.log2(self._median_f0(result) / base)
                self.assertAlmostEqual(shifted, declared, delta=1.2)

    def test_32b_pitch_survives_an_ffmpeg_without_rubberband(self):
        """The build our own macOS instructions produce lacks rubberband.

        Homebrew's formula does not depend on librubberband, and neither does
        Chocolatey's `ffmpeg` package; the runner confirmed it. Nine characters
        transpose pitch, so the fallback is not an edge case - it is what every
        macOS user will actually run.
        """
        import voice_signature_engine as engine
        real = engine._FILTERS_AVAILABLE
        try:
            engine._FILTERS_AVAILABLE = frozenset(
                f for f in engine.available_filters() if f != "rubberband")
            self.assertFalse(engine.has_filter("rubberband"))
            base = self._median_f0(self.voice)
            for name in ("deep_trailer", "child"):
                with self.subTest(character=name):
                    declared = float(load_character(name)["pitch_semitones"])
                    result = self.proc.process_file(
                        str(self.voice), output_path=str(self.out(f"fb_{name}.wav")),
                        target_lufs=-16.0, target_tp=-1.0, character=name,
                        output_format="wav", verify_output=False)
                    shifted = 12 * np.log2(self._median_f0(result) / base)
                    self.assertAlmostEqual(shifted, declared, delta=1.2)
                    self.assertEqual(probe_media(result)["sample_rate"], SR)
        finally:
            engine._FILTERS_AVAILABLE = real

    def test_32c_mastering_survives_an_ffmpeg_without_soxr(self):
        """Homebrew's FFmpeg has no libsoxr, and resampling is not optional.

        Unlike rubberband this sits on the main path, so asking for an engine
        the build does not have fails every render rather than one feature.
        """
        import voice_signature_engine as engine
        real = engine._SOXR_AVAILABLE
        try:
            engine._SOXR_AVAILABLE = False
            self.assertNotIn("soxr", engine.resample_filter(dither="triangular"))
            result = self.proc.process_file(
                str(self.voice), output_path=str(self.out("no_soxr.wav")),
                target_lufs=-16.0, target_tp=-1.0, output_format="wav",
                verify_output=False)
            measured = measure_loudness(result)
            self.assertAlmostEqual(measured["integrated_lufs"], -16.0, delta=0.5)
            self.assertLessEqual(measured["true_peak_dbtp"], -0.7)
            self.assertEqual(probe_media(result)["sample_rate"], SR)
        finally:
            engine._SOXR_AVAILABLE = real

    def test_32d_a_missing_encoder_is_named_rather_than_guessed(self):
        """"Conversion failed!" tells the person holding the file nothing.

        Substituting a different encoder is not the fix - the result would not
        be the format that was asked for - so the format is named and the
        always-available alternatives are offered.
        """
        import voice_signature_engine as engine
        real = engine._ENCODERS_AVAILABLE
        try:
            engine._ENCODERS_AVAILABLE = frozenset(
                e for e in engine.available_encoders() if e != "libvorbis")
            with self.assertRaises(TopVoiceError) as caught:
                engine.require_encoder("ogg", "libvorbis")
            message = str(caught.exception)
            self.assertIn("OGG", message)
            self.assertIn("libvorbis", message)
            self.assertIn("WAV", message)
            # An encoder that is present must not be refused.
            engine.require_encoder("wav", "pcm_s16le")
        finally:
            engine._ENCODERS_AVAILABLE = real

    def test_32e_a_character_names_the_filter_its_ffmpeg_lacks(self):
        """"The characters do not work" has to be answerable.

        Sixteen filters sit behind the twenty-one characters. A build missing
        any one of them breaks a specific set for a reason FFmpeg reports only
        as an exit code, which reaches the person as a job that failed and
        nothing else.
        """
        import voice_signature_engine as engine
        real = engine._FILTERS_AVAILABLE
        try:
            graph = engine.CharacterBuilder.build(load_character("demon"))
            needed = engine.graph_filters(graph)
            self.assertIn("asubboost", needed)
            self.assertEqual(engine.missing_filters(graph), [])

            engine._FILTERS_AVAILABLE = frozenset(
                f for f in engine.available_filters() if f != "asubboost")
            self.assertEqual(engine.missing_filters(graph), ["asubboost"])
            with self.assertRaises(TopVoiceError) as caught:
                engine.require_filters(graph, "اهریمن")
            self.assertIn("asubboost", str(caught.exception))
            self.assertIn("اهریمن", str(caught.exception))

            # and the refusal happens before any rendering is attempted
            with self.assertRaises(TopVoiceError):
                self.proc.process_file(
                    str(self.voice), output_path=str(self.out("nope.wav")),
                    character="demon", output_format="wav", verify_output=False)
        finally:
            engine._FILTERS_AVAILABLE = real

    def test_32f_every_shipped_character_runs_on_a_full_ffmpeg(self):
        """The list is only useful if it is complete: a character needing a
        filter nobody has is a character that never worked."""
        import voice_signature_engine as engine
        for name in available_characters():
            with self.subTest(character=name):
                graph = engine.CharacterBuilder.build(load_character(name))
                self.assertEqual(engine.missing_filters(graph), [],
                                 name + " needs a filter this build lacks")

    def test_33_a_character_still_meets_the_delivery_target(self):
        """The character owns the tone; loudness normalisation still runs after."""
        for name in ("telephone", "demon", "robot"):
            with self.subTest(character=name):
                result = self.proc.process_file(
                    str(self.voice), output_path=str(self.out(f"lvl_{name}.wav")),
                    target_lufs=-16.0, target_tp=-1.0, target_lra=8.0,
                    character=name, output_format="wav", verify_output=False)
                measured = measure_loudness(result)
                self.assertAlmostEqual(measured["integrated_lufs"], -16.0, delta=0.5)
                self.assertLessEqual(measured["true_peak_dbtp"], -0.7)
                self.assertEqual(probe_media(result)["sample_rate"], SR)

    @staticmethod
    def _tilt(path, low, high) -> float:
        """Energy in `high` relative to `low`, in dB.

        A ratio, not an absolute level: the test signal is a harmonic stack on a
        130 Hz fundamental and is therefore bass-dominant to begin with, and
        loudness normalisation rescales everything afterwards. Comparing the same
        pair of bands before and after cancels both.
        """
        data, rate = sf.read(str(path), dtype="float32")
        data = data if data.ndim == 1 else data.mean(axis=1)
        return band_energy_db(data, rate, *high) - band_energy_db(data, rate, *low)

    def test_34_telephone_really_is_the_telephone_band(self):
        """300-3400 Hz is the actual G.711 passband, not a stylistic choice."""
        result = self.proc.process_file(
            str(self.voice), output_path=str(self.out("band.wav")),
            target_lufs=-16.0, character="telephone",
            output_format="wav", verify_output=False)

        low, mid, high = (60, 200), (400, 3000), (6000, 12000)
        # Everything below the passband must lose ground against the passband.
        self.assertGreater(self._tilt(result, low, mid) - self._tilt(self.voice, low, mid),
                           10.0, "the low end was not rolled off")
        # And so must everything above it.
        self.assertLess(self._tilt(result, mid, high) - self._tilt(self.voice, mid, high),
                        -10.0, "the top end was not rolled off")

    def test_35_a_bad_character_spec_is_rejected_with_a_reason(self):
        spec = load_character("telephone")
        spec["band"] = {"high_pass": 4000, "low_pass": 300}      # inverted
        self.assertTrue(CharacterBuilder.validate(spec))
        with self.assertRaises(TopVoiceError):
            CharacterBuilder.build(spec)

        spec = load_character("telephone")
        spec["drive"] = {"type": "rm -rf", "threshold": 0.5}     # not a filter type
        self.assertTrue(CharacterBuilder.validate(spec))
        with self.assertRaises(TopVoiceError):
            CharacterBuilder.build(spec)

        with self.assertRaises(PresetNotFoundError):
            load_character("no_such_character")

    def test_36_character_replaces_the_signature_rather_than_stacking(self):
        """Running a presence lift into a 3.4 kHz telephone band would fight
        the very thing the character exists to produce."""
        plain = self.proc.process_file(
            str(self.voice), output_path=str(self.out("plain.wav")),
            target_lufs=-16.0, output_format="wav", verify_output=False)
        shaped = self.proc.process_file(
            str(self.voice), output_path=str(self.out("shaped.wav")),
            target_lufs=-16.0, character="telephone",
            output_format="wav", verify_output=False)

        # Measured against the midrange, because both files were normalised to
        # the same loudness and only the balance between bands carries meaning.
        mid, air = (400, 3000), (6000, 12000)
        self.assertGreater(self._tilt(plain, mid, air) - self._tilt(shaped, mid, air),
                           10.0, "the character did not replace the signature's top end")

    # -- reference tonal matching ------------------------------------------
    def _make_reference(self) -> Path:
        """The source, re-coloured: thin and bright instead of warm."""
        ref = self.out("reference.wav")
        run_ffmpeg(["-i", str(self.voice), "-af",
                    "equalizer=f=150:t=q:w=1.0:g=-9,"
                    "equalizer=f=3200:t=q:w=1.0:g=8,"
                    "equalizer=f=7000:t=q:w=0.9:g=7",
                    "-c:a", "pcm_f32le", str(ref)])
        return ref

    def test_37_matching_moves_the_source_toward_the_reference(self):
        reference = self._make_reference()
        before = ReferenceMatcher.distance(str(self.voice), str(reference))
        self.assertGreater(before, 2.0, "the reference is not different enough to test with")

        preset = ReferenceMatcher.build_preset(
            str(self.voice), str(reference), "test_match", strength=1.0)
        path = self.out("test_match.json")
        path.write_text(json.dumps(preset, ensure_ascii=False), encoding="utf-8")

        result = VoiceProcessor(str(path)).process_file(
            str(self.voice), output_path=str(self.out("matched.wav")),
            target_lufs=-16.0, output_format="wav", verify_output=False)
        after = ReferenceMatcher.distance(str(result), str(reference))
        self.assertLess(after, before * 0.35,
                        f"matching closed too little of the gap: {before:.2f} -> {after:.2f} dB")

    def test_38_strength_moves_monotonically_toward_the_reference(self):
        """Overlapping peaking filters sum, so writing the wanted curve straight
        into the gains overshoots - full strength once landed further away than
        half. The gains are solved against the overlap instead."""
        reference = self._make_reference()
        before = ReferenceMatcher.distance(str(self.voice), str(reference))
        distances = []
        for strength in (0.25, 0.5, 1.0):
            preset = ReferenceMatcher.build_preset(
                str(self.voice), str(reference), f"m{strength}", strength=strength)
            path = self.out(f"m{strength}.json")
            path.write_text(json.dumps(preset, ensure_ascii=False), encoding="utf-8")
            result = VoiceProcessor(str(path)).process_file(
                str(self.voice), output_path=str(self.out(f"m{strength}.wav")),
                target_lufs=-16.0, output_format="wav", verify_output=False)
            distances.append(ReferenceMatcher.distance(str(result), str(reference)))
        self.assertLess(distances[0], before)
        self.assertLess(distances[1], distances[0])
        self.assertLess(distances[2], distances[1])

    def test_39_the_match_curve_is_bounded_and_declared(self):
        reference = self._make_reference()
        preset = ReferenceMatcher.build_preset(
            str(self.voice), str(reference), "bounded",
            strength=1.0, max_boost_db=4.0, max_cut_db=5.0)
        self.assertTrue(preset["match_layer"])
        for band in preset["match_layer"]:
            self.assertLessEqual(band["gain"], 4.0 + 1e-6)
            self.assertGreaterEqual(band["gain"], -5.0 - 1e-6)
            self.assertIn(band["freq"], ReferenceMatcher.BANDS)
        # the preset says where it came from, so a shared curve is traceable
        self.assertEqual(preset["match_source"]["reference_file"], reference.name)
        self.assertEqual(preset["match_source"]["strength"], 1.0)

    def test_40_the_match_layer_reaches_the_filtergraph(self):
        preset = json.loads(
            (DEFAULT_PRESET_DIR / "my_voice_signature.json").read_text(encoding="utf-8"))
        preset["match_layer"] = [{"freq": 3150.0, "q": 1.6, "gain": 4.0}]
        graph = FiltergraphBuilder.build_filtergraph(preset)
        self.assertIn("equalizer=f=3150.0:t=q:w=1.60:g=4.00", graph)
        run_ffmpeg(["-f", "lavfi", "-i", f"anullsrc=r={SR}:cl=mono",
                    "-af", graph, "-t", "0.3", "-f", "null", "-"])

    def test_41_matching_rejects_a_file_with_no_audio(self):
        with self.assertRaises(TopVoiceError):
            ReferenceMatcher.spectrum(self.silent_video)

    # -- watch folder -----------------------------------------------------
    def test_21_watch_folder_quarantines_a_file_it_cannot_process(self):
        """A failing file used to sit in Input and be retried every poll forever."""
        root = self.dir / "watch"
        daemon = WatchFolderDaemon(
            watch_dir=root / "in", output_dir=root / "out",
            archive_dir=root / "archive", failed_dir=root / "failed",
            preset="my_voice_signature", poll_interval=0.2)
        broken = root / "in" / "broken.wav"
        broken.write_bytes(b"RIFF" + struct.pack("<I", 4) + b"WAVEnot-actually-audio")
        logs: list[str] = []
        daemon.start(log_callback=logs.append)
        deadline = __import__("time").time() + 25
        while __import__("time").time() < deadline:
            if any((root / "failed").iterdir()):
                break
            __import__("time").sleep(0.25)
        daemon.stop()
        self.assertTrue(any((root / "failed").iterdir()), "broken file was not quarantined")
        self.assertFalse(any((root / "in").iterdir()), "broken file stayed in the input folder")

    def test_22_file_readiness_needs_a_stable_size(self):
        """Opening for read succeeds mid-copy on Windows, so size must settle."""
        root = self.dir / "ready"
        daemon = WatchFolderDaemon(
            watch_dir=root / "in", output_dir=root / "out",
            archive_dir=root / "archive", failed_dir=root / "failed",
            preset="my_voice_signature")
        growing = root / "in" / "growing.wav"
        growing.write_bytes(b"0" * 1000)
        self.assertFalse(daemon._is_file_ready(growing))     # first sighting
        growing.write_bytes(b"0" * 5000)                     # still being written
        self.assertFalse(daemon._is_file_ready(growing))
        self.assertTrue(daemon._is_file_ready(growing))      # size settled


def main() -> int:
    print("=" * 70)
    print(" TOPVOICE AI - verification suite")
    print("=" * 70)
    suite = unittest.TestLoader().loadTestsFromTestCase(TopVoiceTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    print("=" * 70)
    print(f" ran {result.testsRun} | failures {len(result.failures)} | errors {len(result.errors)}")
    print("=" * 70)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(main())
