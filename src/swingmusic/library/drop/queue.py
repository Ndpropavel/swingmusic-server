"""
Dropbox job queue.

Jobs are processed one at a time by a background worker thread:

``queued -> resolving -> downloading -> finished | error``

Every track carries its own status (``wait | done | skip | error``) and a human
readable reason, so one failing track never aborts the job. Recent jobs are
persisted to ``<CONFIG_DIR>/swingmusic/drop/jobs.json`` (without the track
list, which can be large) and reloaded on startup.

Resolvers / fetchers / library keys are injectable, so the queue is fully
testable without network access.
"""

from __future__ import annotations

import json
import logging
import os
import queue as queue_mod
import threading
import time
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from swingmusic.library.drop import dedupe as dedupe_mod
from swingmusic.library.drop.fetcher import FetchResult, Fetcher
from swingmusic.library.drop.resolver import (
    DropTrack,
    ResolveError,
    ResolvedPlaylist,
    Resolver,
)

log = logging.getLogger(__name__)

STATE_QUEUED = "queued"
STATE_RESOLVING = "resolving"
STATE_DOWNLOADING = "downloading"
STATE_FINISHED = "finished"
STATE_ERROR = "error"

TRACK_WAIT = "wait"
TRACK_DONE = "done"
TRACK_SKIP = "skip"
TRACK_ERROR = "error"

HISTORY_LIMIT = 50


@dataclass
class JobTrack:
    n: int
    artist: str
    title: str
    status: str = TRACK_WAIT
    reason: str = ""
    detail: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "n": self.n,
            "artist": self.artist,
            "title": self.title,
            "status": self.status,
            "reason": self.reason,
            "detail": self.detail,
        }


@dataclass
class Job:
    id: str
    url: str
    state: str = STATE_QUEUED
    total: int = 0
    done: int = 0
    error: str = ""
    created_at: int = 0
    started_at: int = 0
    finished_at: int = 0
    tracks: list[JobTrack] = field(default_factory=list)
    _persisted: bool = field(default=False, repr=False)

    def counters(self) -> dict[str, int]:
        out = {TRACK_DONE: 0, TRACK_SKIP: 0, TRACK_ERROR: 0, TRACK_WAIT: 0}
        for track in self.tracks:
            out[track.status] = out.get(track.status, 0) + 1
        return out

    def as_dict(self, with_tracks: bool = True) -> dict[str, Any]:
        data: dict[str, Any] = {
            "id": self.id,
            "url": self.url,
            "state": self.state,
            "total": self.total,
            "done": self.done,
            "error": self.error,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "finished_at": self.finished_at,
            "counters": self.counters(),
        }
        if with_tracks:
            data["tracks"] = [t.as_dict() for t in self.tracks]
        return data


class DropQueue:
    """
    In-process queue with a single worker thread.
    """

    def __init__(
        self,
        *,
        resolver_factory: Callable[[], Any] | None = None,
        fetcher_factory: Callable[[], Any] | None = None,
        deduper_factory: Callable[[], Any] | None = None,
        history_path: Path | None = None,
        autostart: bool = True,
        scan_after_job: bool = True,
        on_finished: Callable[[], None] | None = None,
    ):
        self._resolver_factory = resolver_factory or _default_resolver_factory
        self._fetcher_factory = fetcher_factory or _default_fetcher_factory
        self._deduper_factory = deduper_factory or _default_deduper_factory
        self._history_path = history_path
        self._on_finished = on_finished
        self._scan_after_job = scan_after_job

        self.jobs: dict[str, Job] = {}
        self._order: list[str] = []
        self._lock = threading.RLock()
        self._write_lock = threading.Lock()
        self._done_event = threading.Event()
        self._done_event.set()
        self._work: queue_mod.Queue[str | None] = queue_mod.Queue()
        self._thread: threading.Thread | None = None
        self._autostart = autostart

        self.load_history()

    # -- lifecycle
    def start(self) -> None:
        with self._lock:
            if self._thread is not None and self._thread.is_alive():
                return
            self._thread = threading.Thread(target=self._worker, name="drop-worker", daemon=True)
            self._thread.start()

    def stop(self, timeout: float = 5.0) -> None:
        self._work.put(None)
        if self._thread is not None:
            self._thread.join(timeout)

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """
        Waits until the worker finished every queued job AND persisted the
        result (used by tests and by graceful shutdown).
        """
        return self._done_event.wait(timeout)

    # -- API
    def submit(self, url: str) -> Job:
        url = (url or "").strip()
        if not url:
            raise ValueError("empty link")

        job = Job(id=uuid.uuid4().hex[:12], url=url, created_at=int(time.time()))
        with self._lock:
            self.jobs[job.id] = job
            self._order.append(job.id)
        with self._lock:
            self._done_event.clear()
        self._work.put(job.id)

        if self._autostart:
            self.start()

        self.save_history()
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            return self.jobs.get(job_id)

    def recent(self, limit: int = HISTORY_LIMIT) -> list[dict[str, Any]]:
        with self._lock:
            ids = sorted(self.jobs, key=lambda j: self.jobs[j].created_at, reverse=True)[:limit]
            return [self.jobs[j].as_dict(with_tracks=False) for j in ids]

    # -- worker
    def _worker(self) -> None:
        while True:
            job_id = self._work.get()
            was_busy = job_id is not None
            try:
                if job_id is None:
                    return
                job = self.get(job_id)
                if job is None:
                    continue
                self._process(job)
            except Exception as e:  # noqa: BLE001 - the worker must survive
                log.exception("drop worker crashed")
                if job_id is not None:
                    job = self.get(job_id)
                    if job is not None:
                        job.state = STATE_ERROR
                        job.error = str(e)[:300]
                        job.finished_at = int(time.time())
                        job._persisted = True
                self.save_history()
            finally:
                self._work.task_done()
                if was_busy:
                    with self._lock:
                        busy = any(
                            j.state in (STATE_QUEUED, STATE_RESOLVING, STATE_DOWNLOADING)
                            for j in self.jobs.values()
                        )
                    if not busy:
                        self._done_event.set()

    def _process(self, job: Job) -> None:
        job.state = STATE_RESOLVING
        job.started_at = int(time.time())
        job.error = ""

        try:
            resolver = self._resolver_factory()
            playlist = resolver.resolve(job.url)
        except ResolveError as e:
            self._fail(job, str(e))
            return
        except Exception as e:  # noqa: BLE001
            log.warning("drop: resolve failed: %s", e)
            self._fail(job, str(e)[:300])
            return

        tracks: list[DropTrack] = getattr(playlist, "tracks", playlist) or []
        if not tracks:
            self._fail(job, "no tracks found behind this link")
            return

        dedup = self._deduper_factory()
        fetcher = self._fetcher_factory()

        with self._lock:
            job.total = len(tracks)
            job.done = 0
            job.tracks = [
                JobTrack(n=i, artist=t.artist, title=t.title) for i, t in enumerate(tracks, start=1)
            ]
            job.state = STATE_DOWNLOADING

        for track, item in zip(tracks, job.tracks):
            ok, reason = dedup.check(track.artist, track.title)
            if not ok:
                item.status = TRACK_SKIP
                item.reason = reason
                self._advance(job, item)
                continue

            try:
                result: FetchResult = fetcher.fetch(track)
            except Exception as e:  # noqa: BLE001
                item.status = TRACK_ERROR
                item.reason = str(e)[:300]
                self._advance(job, item)
                continue

            if result.status == "done":
                item.status = TRACK_DONE
                item.detail = result.detail
                dedup.add(track.artist, track.title)
            elif result.status == "skip":
                item.status = TRACK_SKIP
                item.reason = result.reason or "skipped"
            else:
                item.status = TRACK_ERROR
                item.reason = result.reason or "download failed"

            self._advance(job, item)

        with self._lock:
            job.done = job.total
            job.state = STATE_FINISHED
            job.finished_at = int(time.time())
            job._persisted = True

        if self._on_finished is not None and self._scan_after_job:
            try:
                self._on_finished()
            except Exception as e:  # noqa: BLE001
                log.warning("drop: post-job hook failed: %s", e)

        self.save_history()

    def _advance(self, job: Job, item: JobTrack) -> None:
        with self._lock:
            job.done = sum(1 for t in job.tracks if t.status != TRACK_WAIT)

    def _fail(self, job: Job, message: str) -> None:
        with self._lock:
            job.state = STATE_ERROR
            job.error = message
            job.finished_at = int(time.time())
            job._persisted = True
        self.save_history()

    # -- history
    def load_history(self) -> None:
        if self._history_path is None:
            return
        try:
            data = json.loads(Path(self._history_path).read_text(encoding="utf-8"))
        except (OSError, ValueError, TypeError):
            return

        if not isinstance(data, dict):
            log.warning("drop: ignoring malformed history file %s", self._history_path)
            return

        raw_jobs = data.get("jobs") or []
        if not isinstance(raw_jobs, list):
            log.warning("drop: ignoring malformed history file %s", self._history_path)
            return

        for raw in raw_jobs:
            if not isinstance(raw, dict) or "id" not in raw:
                continue
            try:
                self._restore_job(raw)
            except (TypeError, ValueError, KeyError) as e:
                # one broken entry must not take down the history (or the app)
                log.warning("drop: skipping malformed history entry %r: %s", raw.get("id"), e)

    def _restore_job(self, raw: dict) -> None:
        state = raw.get("state", STATE_ERROR)
        if state in (STATE_QUEUED, STATE_RESOLVING, STATE_DOWNLOADING):
            # was interrupted by a restart
            state = STATE_ERROR
            raw["error"] = raw.get("error") or "interrupted by server restart"
        job = Job(
            _persisted=True,
            id=raw["id"],
            url=raw.get("url", ""),
            state=state,
            total=int(raw.get("total") or 0),
            done=int(raw.get("done") or 0),
            error=raw.get("error", ""),
            created_at=int(raw.get("created_at") or 0),
            started_at=int(raw.get("started_at") or 0),
            finished_at=int(raw.get("finished_at") or 0),
        )
        self.jobs[job.id] = job

    def save_history(self) -> None:
        if self._history_path is None:
            return
        # concurrent saves (job thread + a request) must not interleave: the
        # lock is held across the write and every tmp file name is unique, so
        # an ``os.replace`` can never publish a half-written document.
        with self._write_lock:
            self._save_history_locked()

    def _save_history_locked(self) -> None:
        path = Path(self._history_path)
        try:
            with self._lock:
                recent = sorted(
                    (j for j in self.jobs.values() if j._persisted),
                    key=lambda j: j.created_at,
                    reverse=True,
                )[:HISTORY_LIMIT]
                data = {"jobs": [j.as_dict(with_tracks=False) for j in recent]}
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_name(f".{path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            os.replace(tmp, path)
        except OSError as e:
            log.debug("drop: history not saved: %s", e)


# ---------------------------------------------------------------------------
# Default factories wired to the real server
# ---------------------------------------------------------------------------


def music_dir() -> Path:
    """
    Download target: ``SWINGMUSIC_DROP_DIR`` > ``MUSIC_DIR`` > first root dir.
    """
    for env in ("SWINGMUSIC_DROP_DIR", "MUSIC_DIR"):
        value = os.environ.get(env)
        if value:
            return Path(value).expanduser()

    from swingmusic.config import UserConfig

    roots = UserConfig().rootDirs or []
    if roots:
        root = roots[0]
        if root == "$home":
            return Path.home()
        return Path(root).expanduser()
    return Path.home() / "Music"


def _default_resolver_factory():
    from swingmusic.library.yandex import client_or_none

    return Resolver(yandex=client_or_none())


def _default_fetcher_factory():
    from swingmusic.library.yandex import client_or_none

    return Fetcher(music_dir=music_dir(), yandex=client_or_none())


def _default_deduper_factory():
    from swingmusic.settings import Paths

    return dedupe_mod.Deduper.from_db(Paths().app_db_path)


def refresh_library_after_job() -> None:
    """
    Picks up the freshly downloaded tracks immediately: a scan of a library is
    started in the background (per-file mtime makes it cheap), and if the
    scanner is already busy the periodic scan will catch up on its next run.
    """
    from swingmusic.library.scanner import ScanInProgress, background_scan

    try:
        background_scan(force=False)
    except ScanInProgress:
        log.info("drop: library busy, downloaded tracks will be indexed by the next scan")


_queue: DropQueue | None = None
_queue_lock = threading.Lock()


def get_drop_queue() -> DropQueue:
    global _queue
    with _queue_lock:
        if _queue is None:
            from swingmusic.settings import Paths

            _queue = DropQueue(
                history_path=Paths().drop_path / "jobs.json",
                on_finished=refresh_library_after_job,
            )
            _queue.start()
        return _queue


def set_drop_queue(q: DropQueue | None) -> None:
    """Test helper."""
    global _queue
    _queue = q


__all__ = [
    "DropQueue",
    "Job",
    "JobTrack",
    "ResolvedPlaylist",
    "STATE_DOWNLOADING",
    "STATE_ERROR",
    "STATE_FINISHED",
    "STATE_QUEUED",
    "STATE_RESOLVING",
    "get_drop_queue",
    "music_dir",
    "set_drop_queue",
]
