"""
Periodic library scanning.

Previously the body of :func:`run_periodic_scans` was commented out, so a
server never noticed files that were copied into the music folder after the
first index (upstream issue #472). The worker below drives the scanner in
:mod:`swingmusic.library.scanner`:

* waits ``scanInterval`` minutes between runs (config ``scanInterval``,
  default 10);
* performs an incremental scan (mtime based): new files are indexed, changed
  files re-parsed, vanished files deleted;
* can be disabled with ``enablePeriodicScans = false`` (or
  ``SWINGMUSIC_PERIODIC_SCAN=0`` / interval ``0``);
* a scan can always be requested right away with ``POST /api/scan``.
"""

import logging
import os
import threading
import time

from swingmusic.config import UserConfig

log = logging.getLogger(__name__)

DEFAULT_SCAN_INTERVAL_MINUTES = 10
MIN_SCAN_INTERVAL_MINUTES = 1

_stop_event = threading.Event()
_worker: threading.Thread | None = None
_worker_lock = threading.Lock()


def periodic_scan_enabled() -> bool:
    env = os.environ.get("SWINGMUSIC_PERIODIC_SCAN")
    if env is not None and env.strip() != "":
        # explicit setting in the environment wins over the config file
        return env.strip().lower() not in ("0", "false", "no", "off")
    return bool(UserConfig().enablePeriodicScans)


def scan_interval_seconds() -> float:
    """
    Interval between periodic scans in seconds. ``SWINGMUSIC_SCAN_INTERVAL``
    (minutes) wins over the config value. Invalid/too small values fall back
    to the default.
    """
    raw = os.environ.get("SWINGMUSIC_SCAN_INTERVAL")
    try:
        minutes = float(raw) if raw not in (None, "") else float(UserConfig().scanInterval)
    except (TypeError, ValueError):
        minutes = float(DEFAULT_SCAN_INTERVAL_MINUTES)

    if minutes < MIN_SCAN_INTERVAL_MINUTES:
        minutes = float(DEFAULT_SCAN_INTERVAL_MINUTES)

    return minutes * 60


def run_periodic_scans(iterations: int | None = None, sleep=None):
    """
    Runs scans forever (or ``iterations`` times when given) until stopped.

    :param iterations: number of scans to run, ``None`` means run forever
        (used by tests to run a bounded number of iterations).
    :param sleep: injectable sleep function that should return early when the
        worker is stopped (tests pass a no-op).
    """
    from swingmusic.library.scanner import ScanInProgress, request_scan

    sleep = sleep or _stop_event.wait
    count = 0

    while not _stop_event.is_set():
        if not periodic_scan_enabled():
            log.info("'run_periodic_scans': periodic scans are disabled.")
            return

        # first scan right away (startup may have skipped it if indexing
        # failed), then one per interval
        try:
            request_scan(force=False, background=False)
        except ScanInProgress:
            log.info("'run_periodic_scans': a scan is already running.")
        except Exception as e:  # never let the worker die
            log.error("'run_periodic_scans': periodic scan failed: %s", e)

        count += 1
        if iterations is not None and count >= iterations:
            return

        wait = scan_interval_seconds()
        if sleep(wait):
            return


def start_periodic_scans() -> bool:
    """
    Starts the periodic scan worker in a daemon thread. Returns False when the
    worker is already running or periodic scans are disabled by config.
    """
    global _worker
    with _worker_lock:
        if _worker is not None and _worker.is_alive():
            return False

        if not periodic_scan_enabled():
            log.info("Periodic scans are disabled. Library changes require POST /api/scan.")
            return False

        _stop_event.clear()
        _worker = threading.Thread(target=run_periodic_scans, name="periodic-scan", daemon=True)
        _worker.start()
        log.info("Periodic scans started (every %s minutes).", scan_interval_seconds() / 60)
        return True


def stop_periodic_scans(timeout: float = 5.0) -> None:
    _stop_event.set()
    if _worker is not None:
        _worker.join(timeout=timeout)


__all__ = [
    "run_periodic_scans",
    "start_periodic_scans",
    "stop_periodic_scans",
    "periodic_scan_enabled",
    "scan_interval_seconds",
]

# keep ``time`` importable for callers that monkeypatch the module clock
_ = time
