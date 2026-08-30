#!/usr/bin/env python3
"""
Tests for the job manager.

The queue is what stands between a public link and a machine that anyone can
occupy, so its limits are asserted rather than assumed.

    python web/test_jobs.py

ساخته شده توسط تیم اوراتوس
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

from jobs import JobManager, State  # noqa: E402

for _s in (sys.stdout, sys.stderr):
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass


def wait_until(predicate, timeout=10.0, interval=0.02):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return False


class JobManagerTests(unittest.TestCase):

    def setUp(self):
        self.dir = Path(tempfile.mkdtemp(prefix="topvoice_jobs_"))
        self.mgr = JobManager(workers=2, per_client=2, retain_seconds=3600)

    def tearDown(self):
        self.mgr.shutdown()

    def _workdir(self, name):
        d = self.dir / name
        d.mkdir(parents=True, exist_ok=True)
        (d / "upload.bin").write_bytes(b"x" * 32)
        return d

    # -- the happy path -------------------------------------------------
    def test_01_a_job_runs_and_reports_its_result(self):
        def runner(job):
            out = job.workdir / "out.wav"
            out.write_bytes(b"result")
            return out

        self.mgr.register("echo", runner)
        job = self.mgr.submit("echo", "client-a", {}, self._workdir("a"))
        self.assertTrue(wait_until(lambda: job.state is State.DONE))
        self.assertEqual(job.public()["download"], "/api/result/" + job.id)
        self.assertEqual(job.result.read_bytes(), b"result")

    def test_02_a_failing_job_reports_why_and_does_not_take_the_pool_down(self):
        def bad(job):
            raise ValueError("این فایل تراک صوتی ندارد")

        def good(job):
            out = job.workdir / "out.wav"
            out.write_bytes(b"ok")
            return out

        self.mgr.register("bad", bad)
        self.mgr.register("good", good)
        failed = self.mgr.submit("bad", "client-a", {}, self._workdir("b1"))
        self.assertTrue(wait_until(lambda: failed.state is State.FAILED))
        self.assertIn("تراک صوتی", failed.error)

        after = self.mgr.submit("good", "client-a", {}, self._workdir("b2"))
        self.assertTrue(wait_until(lambda: after.state is State.DONE))

    # -- the limits that make a public link survivable -------------------
    def test_03_concurrency_is_capped_at_the_worker_count(self):
        started = threading.Semaphore(0)
        release = threading.Event()
        peak = {"n": 0, "live": 0}
        lock = threading.Lock()

        def slow(job):
            with lock:
                peak["live"] += 1
                peak["n"] = max(peak["n"], peak["live"])
            started.release()
            release.wait(10.0)
            with lock:
                peak["live"] -= 1
            out = job.workdir / "out.wav"
            out.write_bytes(b"ok")
            return out

        self.mgr.register("slow", slow)
        jobs = [self.mgr.submit("slow", "c%d" % i, {}, self._workdir("c%d" % i))
                for i in range(6)]
        self.assertTrue(started.acquire(timeout=5))
        self.assertTrue(started.acquire(timeout=5))
        time.sleep(0.2)
        self.assertEqual(peak["n"], 2, "more jobs ran at once than there are workers")
        self.assertGreater(sum(1 for j in jobs if j.state is State.QUEUED), 0)
        release.set()
        self.assertTrue(wait_until(lambda: all(j.state is State.DONE for j in jobs), 15))

    def test_04_one_client_cannot_hold_more_than_its_share(self):
        """The count the API gates on. Without it a single visitor can fill the
        queue and every other visitor waits behind their upload."""
        release = threading.Event()

        def slow(job):
            release.wait(10.0)
            out = job.workdir / "out.wav"
            out.write_bytes(b"ok")
            return out

        self.mgr.register("slow", slow)
        for i in range(3):
            self.mgr.submit("slow", "same-client", {}, self._workdir("d%d" % i))
        self.assertEqual(self.mgr.live_for("same-client"), 3)
        self.assertEqual(self.mgr.live_for("other-client"), 0)
        release.set()

    # -- cancellation ----------------------------------------------------
    def test_05_a_running_job_sees_the_cancel_flag(self):
        saw_cancel = threading.Event()
        entered = threading.Event()

        def watcher(job):
            entered.set()
            for _ in range(500):
                if job.cancel_event.wait(0.02):
                    saw_cancel.set()
                    break
            out = job.workdir / "out.wav"
            out.write_bytes(b"partial")
            return out

        self.mgr.register("watch", watcher)
        job = self.mgr.submit("watch", "client-a", {}, self._workdir("e"))
        self.assertTrue(entered.wait(5))
        self.assertTrue(self.mgr.cancel(job.id, "client-a"))
        self.assertTrue(saw_cancel.wait(5))
        self.assertTrue(wait_until(lambda: job.state is State.CANCELLED))

    def test_06_a_stranger_cannot_cancel_someone_elses_job(self):
        """Job ids travel in URLs. Guessing one must not let anyone stop it."""
        release = threading.Event()

        def slow(job):
            release.wait(10.0)
            out = job.workdir / "out.wav"
            out.write_bytes(b"ok")
            return out

        self.mgr.register("slow", slow)
        job = self.mgr.submit("slow", "owner", {}, self._workdir("f"))
        self.assertFalse(self.mgr.cancel(job.id, "someone-else"))
        self.assertNotEqual(job.state, State.CANCELLED)
        self.assertTrue(self.mgr.cancel(job.id, "owner"))
        release.set()

    def test_07_a_queued_job_can_be_cancelled_before_it_starts(self):
        release = threading.Event()

        def slow(job):
            release.wait(10.0)
            out = job.workdir / "out.wav"
            out.write_bytes(b"ok")
            return out

        self.mgr.register("slow", slow)
        jobs = [self.mgr.submit("slow", "c", {}, self._workdir("g%d" % i))
                for i in range(4)]
        queued = [j for j in jobs if j.state is State.QUEUED]
        self.assertTrue(queued, "expected at least one job to be waiting")
        self.assertTrue(self.mgr.cancel(queued[0].id, "c"))
        self.assertIs(queued[0].state, State.CANCELLED)
        release.set()

    # -- expiry ----------------------------------------------------------
    def test_08_finished_jobs_and_their_uploads_are_deleted_on_a_timer(self):
        """Someone's voice must not sit on the disk after they have their file."""
        def runner(job):
            out = job.workdir / "out.wav"
            out.write_bytes(b"result")
            return out

        self.mgr.register("echo", runner)
        workdir = self._workdir("h")
        job = self.mgr.submit("echo", "client-a", {}, workdir)
        self.assertTrue(wait_until(lambda: job.state is State.DONE))
        self.assertTrue(workdir.exists())

        self.assertEqual(self.mgr.reap(now=time.time()), 0, "reaped too early")
        self.assertTrue(workdir.exists())

        removed = self.mgr.reap(now=time.time() + self.mgr.retain_seconds + 1)
        self.assertEqual(removed, 1)
        self.assertFalse(workdir.exists(), "the upload outlived its job")
        self.assertIsNone(self.mgr.get(job.id))

    def test_09_a_flood_cannot_outrun_the_timer(self):
        """The clock alone is not a bound: enough uploads inside the retention
        window would fill the disk before a single one expires."""
        def runner(job):
            out = job.workdir / "out.wav"
            out.write_bytes(b"r")
            return out

        mgr = JobManager(workers=4, per_client=99, retain_seconds=9999, max_jobs=5)
        mgr.register("echo", runner)
        try:
            jobs = [mgr.submit("echo", "c", {}, self._workdir("i%d" % i))
                    for i in range(12)]
            self.assertTrue(wait_until(
                lambda: all(j.finished is not None for j in jobs), 15))
            mgr.reap()
            self.assertLessEqual(len(mgr._jobs), 5)
            survivors = [j for j in jobs if mgr.get(j.id) is not None]
            self.assertTrue(all(j.workdir.exists() for j in survivors))
        finally:
            mgr.shutdown()

    def test_10_an_unknown_job_kind_is_refused_at_submission(self):
        with self.assertRaises(KeyError):
            self.mgr.submit("nonexistent", "c", {}, self._workdir("j"))


if __name__ == "__main__":
    print("=" * 66)
    print(" job manager - queue, quota, cancellation, expiry")
    print("=" * 66)
    result = unittest.main(argv=[sys.argv[0], "-v"], exit=False).result
    print("=" * 66)
    print(" ran %d | failures %d | errors %d"
          % (result.testsRun, len(result.failures), len(result.errors)))
    print("=" * 66)
    sys.exit(0 if result.wasSuccessful() else 1)
