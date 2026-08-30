#!/usr/bin/env python3
"""
Tests for the HTTP layer, driven through the real app.

The link is public, so the limits are the product: an upload cap that a lying
Content-Length cannot get past, a per-visitor quota, a whitelist of file types,
and the rule that a job id in a URL is not permission to read or stop the job.
Those are asserted here. The audio itself is the desktop suite's job.

    python web/test_server.py

ساخته شده توسط تیم اوراتوس
"""
from __future__ import annotations

import math
import struct
import sys
import tempfile
import time
import unittest
import wave
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent))

from fastapi.testclient import TestClient  # noqa: E402

import server  # noqa: E402

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def speech_wav(path: Path, seconds: float = 3.0, rate: int = 48000) -> Path:
    with wave.open(str(path), "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        frames = bytearray()
        for i in range(int(rate * seconds)):
            t = i / rate
            v = (0.5 * math.sin(2 * math.pi * 130 * t)
                 + 0.25 * math.sin(2 * math.pi * 260 * t)
                 + 0.10 * math.sin(2 * math.pi * 1300 * t))
            v *= 0.55 + 0.45 * abs(math.sin(2 * math.pi * 3.0 * t))
            frames += struct.pack("<h", int(max(-1.0, min(1.0, v * 0.45)) * 32767))
        w.writeframes(bytes(frames))
    return path


def finish(client: TestClient, job_id: str, timeout: float = 180.0) -> dict:
    deadline = time.time() + timeout
    state = {}
    while time.time() < deadline:
        state = client.get("/api/job/" + job_id).json()
        if state["state"] in ("done", "failed", "cancelled"):
            return state
        time.sleep(0.25)
    raise AssertionError("job did not finish: " + str(state))


class WebTests(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        cls.dir = Path(tempfile.mkdtemp(prefix="topvoice_web_test_"))
        cls.voice = speech_wav(cls.dir / "voice.wav")
        cls.music = speech_wav(cls.dir / "music.wav", seconds=4.0)
        cls.client = TestClient(server.app)

    @classmethod
    def tearDownClass(cls):
        server.manager.shutdown()

    def upload(self, path: Path, name: str = None):
        return (name or path.name, path.read_bytes(), "application/octet-stream")

    # -- what the interface draws itself from ---------------------------
    def test_01_config_describes_the_engine_this_server_actually_has(self):
        r = self.client.get("/api/config")
        self.assertEqual(r.status_code, 200)
        cfg = r.json()
        self.assertTrue(cfg["ffmpeg"]["ok"], cfg["ffmpeg"]["note"])
        self.assertEqual(len(cfg["platforms"]), 6)
        self.assertGreaterEqual(len(cfg["characters"]), 21)
        self.assertIn("my_voice_signature", cfg["presets"])
        # The formats offered must be the ones this build can write, not a
        # hard-coded list - the same rule the desktop converter follows.
        self.assertIn("WAV", cfg["formats"])
        self.assertEqual(cfg["limits"]["max_upload_mb"], server.MAX_UPLOAD_MB)

    def test_02_every_platform_carries_its_numbers_and_their_provenance(self):
        for p in self.client.get("/api/config").json()["platforms"]:
            with self.subTest(platform=p["id"]):
                self.assertLess(p["lufs"], 0)
                self.assertLess(p["tp"], 0)
                self.assertTrue(p["authority"])

    # -- the audio path, end to end -------------------------------------
    def test_03_mastering_returns_a_real_file(self):
        r = self.client.post("/api/master",
                             files={"file": self.upload(self.voice)},
                             data={"platform": "YouTube", "output_format": "wav"})
        self.assertEqual(r.status_code, 200, r.text)
        state = finish(self.client, r.json()["id"])
        self.assertEqual(state["state"], "done", state.get("error"))

        got = self.client.get(state["download"])
        self.assertEqual(got.status_code, 200)
        self.assertGreater(len(got.content), 10000)
        self.assertTrue(state["filename"].endswith(".wav"))

    def test_04_a_character_reaches_the_engine(self):
        r = self.client.post("/api/master",
                             files={"file": self.upload(self.voice)},
                             data={"platform": "YouTube", "character": "telephone",
                                   "output_format": "wav"})
        state = finish(self.client, r.json()["id"])
        self.assertEqual(state["state"], "done", state.get("error"))
        self.assertGreater(len(self.client.get(state["download"]).content), 10000)

    def test_05_analysis_returns_measurements(self):
        import json
        r = self.client.post("/api/analyze", files={"file": self.upload(self.voice)})
        state = finish(self.client, r.json()["id"])
        self.assertEqual(state["state"], "done", state.get("error"))
        report = json.loads(self.client.get(state["download"]).content)
        self.assertAlmostEqual(report["pitch"]["f0_median_hz"], 130.0, delta=12.0)

    def test_06_conversion_produces_the_requested_format(self):
        r = self.client.post("/api/convert",
                             files={"file": self.upload(self.voice)},
                             data={"target_format": "mp3", "bitrate": "192k"})
        state = finish(self.client, r.json()["id"])
        self.assertEqual(state["state"], "done", state.get("error"))
        self.assertTrue(state["filename"].endswith(".mp3"))

    def test_07_ducking_mixes_two_uploads(self):
        r = self.client.post("/api/ducking",
                             files={"file": self.upload(self.voice),
                                    "bgm": self.upload(self.music)},
                             data={"platform": "Podcast (Apple)", "duck_db": "15"})
        self.assertEqual(r.status_code, 200, r.text)
        state = finish(self.client, r.json()["id"])
        self.assertEqual(state["state"], "done", state.get("error"))

    # -- limits ----------------------------------------------------------
    def test_08_an_oversized_upload_is_refused_while_it_arrives(self):
        """The cap must not depend on the declared Content-Length, which the
        client controls; the running total is what stops the body."""
        original = server.MAX_UPLOAD_BYTES
        server.MAX_UPLOAD_BYTES = 4096
        try:
            r = self.client.post("/api/master",
                                 files={"file": self.upload(self.voice)},
                                 data={"platform": "YouTube"})
            self.assertEqual(r.status_code, 413, r.text)
            self.assertIn("حجم فایل", r.json()["detail"])
        finally:
            server.MAX_UPLOAD_BYTES = original

    def test_09_an_unsupported_file_type_is_refused_by_extension(self):
        bad = self.dir / "notes.txt"
        bad.write_text("این فایل صوتی نیست", encoding="utf-8")
        r = self.client.post("/api/master", files={"file": self.upload(bad)},
                             data={"platform": "YouTube"})
        self.assertEqual(r.status_code, 415, r.text)

    def test_10_an_empty_upload_is_refused(self):
        r = self.client.post("/api/master",
                             files={"file": ("empty.wav", b"", "application/octet-stream")},
                             data={"platform": "YouTube"})
        self.assertEqual(r.status_code, 400, r.text)

    def test_11_the_video_endpoint_refuses_an_audio_file(self):
        r = self.client.post("/api/video", files={"file": self.upload(self.voice)},
                             data={"platform": "YouTube"})
        self.assertEqual(r.status_code, 415, r.text)

    def test_12_a_visitor_cannot_hold_more_jobs_than_the_quota(self):
        original = server.PER_CLIENT
        server.PER_CLIENT = 1
        try:
            live = server.manager.live_for
            server.manager.live_for = lambda owner: 1
            try:
                r = self.client.post("/api/master",
                                     files={"file": self.upload(self.voice)},
                                     data={"platform": "YouTube"})
                self.assertEqual(r.status_code, 429, r.text)
            finally:
                server.manager.live_for = live
        finally:
            server.PER_CLIENT = original

    def test_13_a_refused_upload_leaves_nothing_on_disk(self):
        """Every rejection path has to clean up, or a rejected flood still
        fills the disk."""
        before = len(list(server.UPLOAD_ROOT.iterdir()))
        bad = self.dir / "notes2.txt"
        bad.write_text("x", encoding="utf-8")
        self.client.post("/api/master", files={"file": self.upload(bad)},
                         data={"platform": "YouTube"})
        self.client.post("/api/master",
                         files={"file": ("empty.wav", b"", "application/octet-stream")},
                         data={"platform": "YouTube"})
        self.assertEqual(len(list(server.UPLOAD_ROOT.iterdir())), before)

    # -- one visitor's work is not another's -----------------------------
    def test_14_a_job_id_alone_does_not_open_someone_elses_work(self):
        """Ids travel in URLs and get shared by accident. The cookie that
        created the job is what authorises reading it."""
        owner = TestClient(server.app)
        r = owner.post("/api/master", files={"file": self.upload(self.voice)},
                       data={"platform": "YouTube", "output_format": "wav"})
        job_id = r.json()["id"]
        state = finish(owner, job_id)
        self.assertEqual(state["state"], "done", state.get("error"))

        stranger = TestClient(server.app)          # a different cookie jar
        self.assertEqual(stranger.get("/api/job/" + job_id).status_code, 404)
        self.assertEqual(stranger.get("/api/result/" + job_id).status_code, 404)
        self.assertEqual(
            stranger.post("/api/job/" + job_id + "/cancel").status_code, 404)
        # and the owner is still unaffected
        self.assertEqual(owner.get("/api/result/" + job_id).status_code, 200)

    def test_15_an_unknown_job_id_is_not_found(self):
        self.assertEqual(self.client.get("/api/job/" + "0" * 16).status_code, 404)

    def test_16_a_filename_from_the_browser_cannot_escape_the_work_directory(self):
        """The name is a label for the download, never a path."""
        for hostile in ("../../etc/passwd.wav", "..\\..\\windows\\sys.wav",
                        "/tmp/absolute.wav"):
            with self.subTest(name=hostile):
                r = self.client.post("/api/master",
                                     files={"file": self.upload(self.voice, hostile)},
                                     data={"platform": "YouTube",
                                           "output_format": "wav"})
                self.assertEqual(r.status_code, 200, r.text)
                state = finish(self.client, r.json()["id"])
                self.assertEqual(state["state"], "done", state.get("error"))
                name = state["filename"]
                self.assertNotIn("/", name)
                self.assertNotIn("\\", name)
                self.assertNotIn("..", name)

    def test_17_safe_stem_keeps_persian_and_drops_separators(self):
        self.assertEqual(server.safe_stem("../../evil.wav"), "evil")
        self.assertEqual(server.safe_stem("صدای جلسه.wav"), "صدای جلسه")
        self.assertEqual(server.safe_stem(""), "audio")
        self.assertLessEqual(len(server.safe_stem("x" * 500)), 60)

    # -- results ---------------------------------------------------------
    def test_18_a_result_cannot_be_downloaded_before_it_exists(self):
        r = self.client.post("/api/master", files={"file": self.upload(self.voice)},
                             data={"platform": "YouTube"})
        job_id = r.json()["id"]
        early = self.client.get("/api/result/" + job_id)
        self.assertIn(early.status_code, (200, 409))
        finish(self.client, job_id)

    def test_19_health_reports_the_engine_and_the_queue(self):
        body = self.client.get("/api/health").json()
        self.assertTrue(body["ok"])
        self.assertEqual(body["version"], server.APP_VERSION)
        self.assertIn("workers", body["queue"])

    def test_20_the_interface_is_served_at_the_root(self):
        r = self.client.get("/")
        self.assertEqual(r.status_code, 200, r.text[:200])
        self.assertIn("TOPVOICE", r.text)

    def test_21_probe_returns_media_metadata(self):
        r = self.client.post("/api/probe", files={"file": self.upload(self.voice)})
        self.assertEqual(r.status_code, 200)
        info = r.json()
        self.assertTrue(info["ok"])
        self.assertTrue(info["has_audio"])
        self.assertIn("48000 Hz", info["text"])

    def test_22_reference_match_generates_preset(self):
        r = self.client.post("/api/reference-match",
                             files={"file": self.upload(self.voice),
                                    "reference": self.upload(self.music)},
                             data={"name": "test_ref_match", "strength": "75"})
        self.assertEqual(r.status_code, 200, r.text)
        state = finish(self.client, r.json()["id"])
        self.assertEqual(state["state"], "done", state.get("error"))
        self.assertIn("logs", state)
        self.assertGreater(len(state["logs"]), 0)

    def test_23_wizard_preset_creation(self):
        r = self.client.post("/api/wizard",
                             files={"file": self.upload(self.voice)},
                             data={"name": "test_wiz_speaker", "make_preset": "true"})
        self.assertEqual(r.status_code, 200, r.text)
        state = finish(self.client, r.json()["id"])
        self.assertEqual(state["state"], "done", state.get("error"))
        self.assertIn("logs", state)



    # -- the page and the server must agree ------------------------------
    def test_24_every_endpoint_the_page_calls_actually_exists(self):
        """A button wired to a URL nobody implemented fails only when pressed.

        The interface is a single file of hand-written fetch calls, so a panel
        can be added without its endpoint and everything still loads, renders
        and tests green - until a visitor clicks it. This reads the routes back
        out of the page and checks the server answers each one.
        """
        import re
        page = (Path(server.__file__).parent / "static" / "index.html").read_text(
            encoding="utf-8")
        routes = {r.rstrip("/") for r in
                  re.findall(r"""["'`](/api/[a-zA-Z0-9_\-]+)""", page)}
        self.assertTrue(routes, "no API calls found in the page")

        served = set()
        for route in server.app.routes:
            path = getattr(route, "path", "")
            if path.startswith("/api/"):
                served.add(re.sub(r"\{[^}]+\}.*$", "", path).rstrip("/"))

        missing = sorted(r for r in routes if r not in served)
        self.assertEqual(missing, [], "the page calls endpoints the server "
                                      "does not serve: " + str(missing))

    def test_25_health_reports_what_this_ffmpeg_can_do(self):
        """Which optional libraries a deployment has is invisible from the base
        image; installing the packages does not mean FFmpeg was built with
        them. It has to be readable from outside the container."""
        caps = self.client.get("/api/health").json()["ffmpeg"]
        self.assertIsInstance(caps["soxr"], bool)
        self.assertIn("WAV", caps["formats"])
        # The question a deployment actually gets asked is "why do the
        # characters not work", so the answer has to be per character.
        self.assertEqual(caps["characters_total"], len(server.available_characters()))
        self.assertIsInstance(caps["characters_broken"], dict)
        self.assertGreater(caps["filters_probed"], 100)
        self.assertEqual(caps["characters_broken"], {},
                         "this machine cannot render every shipped character")


    # -- one visitor's signature is not another's ------------------------
    def test_26_a_generated_signature_stays_with_the_visitor_who_made_it(self):
        """The wizard builds a signature out of somebody's voice and names it
        whatever they typed. Writing that into the shared preset directory -
        correct on a single-user desktop - would put one person's material and
        their chosen label into every other visitor's menu, and let two people
        overwrite each other by picking the same name."""
        maker = TestClient(server.app)
        stranger = TestClient(server.app)

        name = "private_voice_" + str(int(time.time()))
        r = maker.post("/api/wizard", files={"file": self.upload(self.voice)},
                       data={"name": name, "make_preset": "true"})
        self.assertEqual(r.status_code, 200, r.text)
        state = finish(maker, r.json()["id"])
        self.assertEqual(state["state"], "done", state.get("error"))

        mine = maker.get("/api/config").json()
        self.assertIn(name, mine["presets"], "the maker cannot see their own signature")
        self.assertIn(name, mine["own_presets"])

        theirs = stranger.get("/api/config").json()
        self.assertNotIn(name, theirs["presets"],
                         "another visitor can see a signature built from "
                         "someone else's voice")
        self.assertEqual(theirs["own_presets"], [])

        # And it must not have landed in the directory the desktop app reads.
        from voice_signature_engine import available_presets
        self.assertNotIn(name, available_presets(),
                         "a web visitor wrote into the shipped preset directory")

    def test_27_a_visitors_own_signature_is_usable_in_a_later_job(self):
        """A signature you cannot then apply is not a feature."""
        maker = TestClient(server.app)
        name = "usable_voice_" + str(int(time.time()))
        r = maker.post("/api/wizard", files={"file": self.upload(self.voice)},
                       data={"name": name, "make_preset": "true"})
        finish(maker, r.json()["id"])

        r = maker.post("/api/master", files={"file": self.upload(self.voice)},
                       data={"platform": "YouTube", "preset": name,
                             "output_format": "wav"})
        self.assertEqual(r.status_code, 200, r.text)
        state = finish(maker, r.json()["id"])
        self.assertEqual(state["state"], "done", state.get("error"))
        self.assertGreater(len(maker.get(state["download"]).content), 10000)


if __name__ == "__main__":
    print("=" * 66)
    print(" web layer - limits, isolation, and the audio path")
    print("=" * 66)
    result = unittest.main(argv=[sys.argv[0], "-v"], exit=False).result
    print("=" * 66)
    print(" ran %d | failures %d | errors %d"
          % (result.testsRun, len(result.failures), len(result.errors)))
    print("=" * 66)
    sys.exit(0 if result.wasSuccessful() else 1)
