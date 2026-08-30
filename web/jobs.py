#!/usr/bin/env python3
"""
Run the engine's long operations off the request thread.

Mastering runs at about ten times real time, so a one-hour recording occupies a
core for six minutes. That cannot happen inside an HTTP request: the browser
would time out, a refresh would start the work a second time, and nothing could
report progress. Work is therefore accepted, queued, and polled.

The engine already takes a progress callback and a cancel event, so this stays
thin: it owns the thread pool, the job records and the clock, and knows nothing
about audio.

ساخته شده توسط تیم اوراتوس
"""
from __future__ import annotations

import shutil
import threading
import time
import uuid
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional


class State(str, Enum):
    QUEUED = "queued"
    RUNNING = "running"
    DONE = "done"
    FAILED = "failed"
    CANCELLED = "cancelled"


TERMINAL = (State.DONE, State.FAILED, State.CANCELLED)


@dataclass
class Job:
    id: str
    kind: str
    owner: str                      # the client this job is charged to
    state: State = State.QUEUED
    progress: float = 0.0
    message: str = "در صف"
    error: str = ""
    result: Optional[Path] = None
    result_name: str = ""
    payload: Dict[str, Any] = field(default_factory=dict)
    logs: List[str] = field(default_factory=list)
    created: float = field(default_factory=time.time)
    finished: Optional[float] = None
    workdir: Optional[Path] = None
    cancel_event: threading.Event = field(default_factory=threading.Event)

    def add_log(self, text: str) -> None:
        clean = str(text).strip()
        if clean:
            self.logs.append(clean)
            if len(self.logs) > 400:
                self.logs = self.logs[-400:]

    def public(self) -> Dict[str, Any]:
        """What the browser is allowed to see. No filesystem path leaves here."""
        return {
            "id": self.id,
            "kind": self.kind,
            "state": self.state.value,
            "progress": round(self.progress, 3),
            "message": self.message,
            "error": self.error,
            "logs": self.logs,
            "download": "/api/result/" + self.id if self.state is State.DONE else None,
            "filename": self.result_name,
            "elapsed": round((self.finished or time.time()) - self.created, 1),
        }


class JobManager:
    """A bounded queue of background jobs, with per-client fairness.

    Bounded deliberately. Anyone holding the link can start work, so an
    unbounded pool is an invitation: one person queueing fifty files would put
    everyone else behind six hours of audio. Concurrency is capped globally and
    each client may hold only a couple of live jobs at a time.
    """

    def __init__(self, workers: int = 2, per_client: int = 2,
                 retain_seconds: float = 1800.0, max_jobs: int = 200) -> None:
        self.workers = workers
        self.per_client = per_client
        self.retain_seconds = retain_seconds
        self.max_jobs = max_jobs

        self._jobs: Dict[str, Job] = {}
        self._queue: List[str] = []
        self._running = 0
        self._lock = threading.RLock()
        self._stop = threading.Event()
        self._runners: Dict[str, Callable[[Job], Path]] = {}

        self._reaper = threading.Thread(target=self._reap_loop, daemon=True)
        self._reaper.start()

    # -- registration --------------------------------------------------
    def register(self, kind: str, runner: Callable[[Job], Path]) -> None:
        """A runner turns a job's payload into a finished file."""
        self._runners[kind] = runner

    # -- submission ----------------------------------------------------
    def live_for(self, owner: str) -> int:
        with self._lock:
            return sum(1 for j in self._jobs.values()
                       if j.owner == owner and j.state not in TERMINAL)

    def submit(self, kind: str, owner: str, payload: Dict[str, Any],
               workdir: Path) -> Job:
        if kind not in self._runners:
            raise KeyError("unknown job kind: " + kind)
        job = Job(id=uuid.uuid4().hex[:16], kind=kind, owner=owner,
                  payload=payload, workdir=workdir)
        with self._lock:
            self._jobs[job.id] = job
            self._queue.append(job.id)
        self._pump()
        return job

    def get(self, job_id: str) -> Optional[Job]:
        with self._lock:
            return self._jobs.get(job_id)

    def cancel(self, job_id: str, owner: str) -> bool:
        """Only the client that started a job may stop it."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.owner != owner or job.state in TERMINAL:
                return False
            job.cancel_event.set()
            if job.state is State.QUEUED:
                job.state = State.CANCELLED
                job.message = "لغو شد"
                job.finished = time.time()
                if job.id in self._queue:
                    self._queue.remove(job.id)
        return True

    def stats(self) -> Dict[str, Any]:
        with self._lock:
            by_state: Dict[str, int] = {}
            for j in self._jobs.values():
                by_state[j.state.value] = by_state.get(j.state.value, 0) + 1
            return {"running": self._running, "queued": len(self._queue),
                    "workers": self.workers, "total": len(self._jobs),
                    "by_state": by_state}

    # -- execution -----------------------------------------------------
    def _pump(self) -> None:
        starting: List[Job] = []
        with self._lock:
            while self._queue and self._running < self.workers:
                job = self._jobs[self._queue.pop(0)]
                if job.state is not State.QUEUED:
                    continue
                job.state = State.RUNNING
                job.message = "شروع پردازش"
                self._running += 1
                starting.append(job)
        for job in starting:
            threading.Thread(target=self._run, args=(job,), daemon=True).start()

    def _run(self, job: Job) -> None:
        try:
            result = self._runners[job.kind](job)
            if job.cancel_event.is_set():
                job.state = State.CANCELLED
                job.message = "لغو شد"
            else:
                job.result = Path(result)
                job.result_name = job.result.name
                job.state = State.DONE
                job.progress = 1.0
                job.message = "آماده"
        except Exception as exc:                  # noqa: BLE001 - reported, never swallowed
            if job.cancel_event.is_set():
                job.state = State.CANCELLED
                job.message = "لغو شد"
            else:
                job.state = State.FAILED
                job.error = str(exc)[:500]
                job.message = "پردازش ناموفق"
        finally:
            job.finished = time.time()
            with self._lock:
                self._running -= 1
            self._pump()

    # -- expiry --------------------------------------------------------
    def _reap_loop(self) -> None:
        while not self._stop.wait(30.0):
            try:
                self.reap()
            except Exception:                     # noqa: BLE001
                pass                              # one bad sweep must not kill the reaper

    def reap(self, now: Optional[float] = None) -> int:
        """Delete finished jobs and their files once they have aged out.

        People upload their own voice here. Keeping it after they have their
        result is a liability with no upside, so files go on a timer rather
        than waiting for a disk to fill up.
        """
        now = now if now is not None else time.time()
        removed: List[Job] = []
        with self._lock:
            for job in self._jobs.values():
                if job.finished is not None and now - job.finished > self.retain_seconds:
                    removed.append(job)
            # A flood of uploads must not outrun the timer.
            if len(self._jobs) - len(removed) > self.max_jobs:
                spare = sorted((j for j in self._jobs.values()
                                if j.finished is not None and j not in removed),
                               key=lambda j: j.finished or 0.0)
                overflow = len(self._jobs) - len(removed) - self.max_jobs
                removed.extend(spare[:overflow])
            for job in removed:
                self._jobs.pop(job.id, None)
        for job in removed:
            if job.workdir:
                shutil.rmtree(job.workdir, ignore_errors=True)
        return len(removed)

    def shutdown(self) -> None:
        self._stop.set()
        with self._lock:
            for job in self._jobs.values():
                job.cancel_event.set()
