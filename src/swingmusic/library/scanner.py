"""
Library scanner: incremental indexing by mtime, phantom-row cleanup, duplicate
protection and the periodic background scan.

The scanner is deliberately written as plain functions/classes with explicit
dependencies (``db``, ``db_engine``, ``walk``, ``parse``) so that it can be
unit-tested against a throw-away sqlite file and a temp music directory without
constructing the whole application.

Scan semantics (``scan_library``):

* walk every configured root directory (works for read-only mounts);
* for each supported audio file compare its mtime with the indexed row: new or
  changed files are parsed and upserted; unchanged files are left alone;
* rows whose file disappeared, moved, or now lives outside the roots are
  deleted (phantom cleanup -- this also covers renames);
* before inserting, any pre-existing row with the same filepath is removed, and
  ``ON CONFLICT(filepath) DO UPDATE`` is used, so one filepath never exists
  twice (legacy databases may still hold duplicates left by older versions).

Writes nothing next to the audio files. Cover/lyrics side products go to the
config directory (see ``covers`` / ``lyrics`` modules).
"""

from __future__ import annotations

import functools
import logging
import os
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

log = logging.getLogger(__name__)

DEFAULT_SCAN_INTERVAL_MINUTES = 10

# ---------------------------------------------------------------------------
# Data types
# ---------------------------------------------------------------------------


@dataclass
class ScanResult:
    added: int = 0
    updated: int = 0
    removed: int = 0
    unchanged: int = 0
    failed: int = 0
    duration: float = 0.0
    phantom_removed: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "added": self.added,
            "updated": self.updated,
            "removed": self.removed,
            "unchanged": self.unchanged,
            "failed": self.failed,
            "duration": round(self.duration, 3),
        }


class ScanInProgress(RuntimeError):
    """Raised when a scan is requested while another one is running."""


# ---------------------------------------------------------------------------
# File walking and parsing (defaults wire into the rest of the app)
# ---------------------------------------------------------------------------


def default_walk(root: str) -> list[str]:
    from swingmusic.utils.filesystem import walk_music_files

    return walk_music_files(root)


def default_parse(filepath: str) -> dict | None:
    from swingmusic.config import UserConfig
    from swingmusic.lib.tagger import parse_file_tags

    return parse_file_tags(filepath, UserConfig())


def _log_progress(index: int, total: int) -> None:
    # every 100 files, so a first scan of a big library is visible in the log
    if index == total or index % 100 == 0:
        log.info("scan: parsed %d/%d changed files", index, total)


@dataclass
class ResolvedRoots:
    roots: list[str] = field(default_factory=list)
    missing: list[str] = field(default_factory=list)

    def prefixes(self) -> tuple[str, ...]:
        return tuple(os.path.join(os.path.realpath(r), "") for r in self.roots)


def resolve_roots(root_dirs: Iterable[str] | None = None) -> ResolvedRoots:
    from swingmusic.lib.tagger import resolve_root_dirs

    if root_dirs is None:
        from swingmusic.config import UserConfig

        root_dirs = UserConfig().rootDirs

    resolved = resolve_root_dirs(list(root_dirs or []))
    out = ResolvedRoots()
    for root in resolved:
        if not root:
            continue
        real = os.path.realpath(os.path.expanduser(root))
        if not os.path.isdir(real):
            out.missing.append(root)
            continue
        if real not in out.roots:
            out.roots.append(real)
    return out


def scan_roots_exist(roots: ResolvedRoots) -> bool:
    """
    Guard against wiping the library when a mount is temporarily unavailable:
    scanning is allowed when at least one root is reachable and none of the
    configured roots is missing.
    """
    return bool(roots.roots) and not roots.missing


# ---------------------------------------------------------------------------
# Database adapter
# ---------------------------------------------------------------------------


class SQLAlchemyTrackDb:
    """
    Default store backed by the app's SQLAlchemy models.

    The import is lazy so tests can pass their own small adapter.
    """

    @property
    def table(self):
        from swingmusic.db.libdata import TrackTable

        return TrackTable

    def all_rows(self) -> list[tuple[str, int]]:
        from sqlalchemy import select

        from swingmusic.db.engine import DbEngine
        from swingmusic.db.libdata import TrackTable

        with DbEngine.manager() as conn:
            rows = conn.execute(select(TrackTable.filepath, TrackTable.last_mod)).all()
        return [(fp, int(lm or 0)) for fp, lm in rows]

    def delete(self, filepaths: Iterable[str]) -> int:
        from sqlalchemy import delete

        from swingmusic.db.engine import DbEngine
        from swingmusic.db.libdata import TrackTable

        from swingmusic.library.sqlbatch import delete_by_filepaths

        paths = list(filepaths)
        if not paths:
            return 0
        with DbEngine.manager(commit=True) as conn:
            return delete_by_filepaths(conn, TrackTable, paths)

    def upsert(self, items: list[dict[str, Any]]) -> None:
        from swingmusic.db.engine import DbEngine
        from swingmusic.db.libdata import TrackTable
        from swingmusic.library.sqlbatch import delete_by_filepaths, insert_rows

        if not items:
            return

        # drop any pre-existing row for the same filepaths first: guarantees a
        # single row per filepath even if an old db already has duplicates
        paths = [item["filepath"] for item in items]
        with DbEngine.manager(commit=True) as conn:
            delete_by_filepaths(conn, TrackTable, paths)
            # rows for these paths were just deleted, so a plain insert of
            # the de-duplicated batch is enough (and does not depend on a
            # unique index that legacy databases may not have)
            deduped = _dedupe_by_filepath(items)
            if deduped:
                insert_rows(conn, TrackTable, deduped)


# ---------------------------------------------------------------------------
# Core scan
# ---------------------------------------------------------------------------


FILEPATH_INDEX_SQL = "CREATE UNIQUE INDEX IF NOT EXISTS ix_track_filepath ON track (filepath)"


def filepath_hash(filepath: str) -> str:
    """
    Stable, short id of a file path: the last component of the web client's
    ``pathhash`` (see ``Track.pathhash``), used in URLs such as
    ``/api/lyrics/<pathhash>/<name>``.
    """
    from swingmusic.utils.hashing import create_hash

    return create_hash(filepath.rstrip("/") + "/")


def ensure_filepath_unique_index() -> None:
    """
    (Re)creates ``ix_track_filepath`` (one row per audio file). Databases
    created by older versions may lack it; it is installed once the data is
    known to be de-duplicated.
    """
    from sqlalchemy import text

    from swingmusic.db.engine import DbEngine

    with DbEngine.manager(commit=True) as conn:
        conn.execute(text(FILEPATH_INDEX_SQL))


def _dedupe_by_filepath(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """
    Keeps the last row per filepath -- one filepath never yields two rows.
    """
    by_path: dict[str, dict[str, Any]] = {}
    for item in items:
        by_path[item["filepath"]] = item
    return list(by_path.values())


def _mtime(path: str) -> int:
    try:
        return round(os.path.getmtime(path))
    except OSError:
        return -1


def scan_library(
    *,
    db: Any = None,
    walk: Callable[[str], list[str]] | None = None,
    parse: Callable[[str], dict | None] | None = None,
    root_dirs: Iterable[str] | None = None,
    progress: Callable[[int, int], None] | None = None,
    force: bool = False,
) -> ScanResult:
    """
    Runs one incremental scan and returns counters.

    :param force: re-parse every file (full content refresh), but still
        deduplicate and clean phantoms.
    """
    started = time.time()
    db = db or SQLAlchemyTrackDb()
    walk = walk or default_walk
    parse = parse or default_parse
    result = ScanResult()

    roots = resolve_roots(root_dirs)
    if not roots.roots:
        log.warning("scan: no root directories configured")
        return result

    if not scan_roots_exist(roots):
        # do NOT delete anything: a missing mount must not empty the library
        log.warning(
            "scan: roots unavailable (%s), skipping removal of missing files",
            ", ".join(roots.missing),
        )
        guarded = True
    else:
        guarded = False

    on_disk: dict[str, int] = {}
    for root in roots.roots:
        for filepath in walk(root):
            on_disk[filepath] = _mtime(filepath)

    known: dict[str, int] = {}
    duplicates: set[str] = set()
    for filepath, last_mod in db.all_rows():
        try:
            filepath = Path(filepath).as_posix()
        except (TypeError, ValueError):
            continue
        if filepath in known:
            duplicates.add(filepath)
        known[filepath] = last_mod

    # phantom cleanup: rows for files that no longer exist or left the roots
    prefixes = roots.prefixes()
    missing = {
        fp for fp in known if fp not in on_disk and not any(fp.startswith(p) for p in prefixes)
    }
    if not guarded:
        missing |= {fp for fp in known if fp not in on_disk}

    if duplicates:
        missing |= duplicates

    if missing:
        result.removed = db.delete(missing)
        result.phantom_removed = result.removed
        for fp in missing:
            known.pop(fp, None)

    to_parse: list[str] = []
    for filepath, mtime in on_disk.items():
        if mtime < 0:
            continue
        if force or filepath not in known:
            to_parse.append(filepath)
        elif known[filepath] != mtime:
            to_parse.append(filepath)
        else:
            result.unchanged += 1

    items: list[dict[str, Any]] = []
    total = len(to_parse)
    for index, filepath in enumerate(to_parse, start=1):
        try:
            tags = parse(filepath)
        except Exception as e:  # a single unreadable file must not stop the scan
            log.warning("scan: failed to parse %s: %s", filepath, e)
            tags = None

        if not tags:
            result.failed += 1
        else:
            tags["filepath"] = Path(filepath).as_posix()
            # one identity per file: the hash is derived from the path, not
            # from the (separator-split / mapped) tag text, so it is stable
            # across restarts and settings changes and never collides between
            # files with identical tags (e.g. "01.mp3" and "02.mp3").
            tags["trackhash"] = filepath_hash(tags["filepath"])
            items.append(tags)

            # counters describe what actually landed in the database
            if filepath not in known:
                result.added += 1
            else:
                result.updated += 1

        if progress is not None:
            progress(index, total)

    db.upsert(items)

    if duplicates or missing:
        try:
            ensure_filepath_unique_index()
        except Exception as e:  # pragma: no cover - index is an optimisation
            log.debug("scan: could not ensure filepath index: %s", e)

    result.duration = time.time() - started
    log.info(
        "scan finished: +%d ~%d -%d =%d failed=%d in %.2fs",
        result.added,
        result.updated,
        result.removed,
        result.unchanged,
        result.failed,
        result.duration,
    )
    return result


# ---------------------------------------------------------------------------
# In-memory store refresh after a scan (only when the app is running)
# ---------------------------------------------------------------------------


def refresh_memory_stores(full_scan: bool = False) -> None:
    """
    Reloads the in-memory stores from the database after a scan and re-runs the
    light-weight post-processing (colors, favorites mapping, thumbnails).
    Safe to call with empty stores.
    """
    from time import time

    from swingmusic.lib.collectives import Collectives
    from swingmusic.lib.mapstuff import (
        map_album_colors,
        map_artist_colors,
        map_favorites,
        map_scrobble_data,
        map_trackhash_repairs,
    )
    from swingmusic.lib.recipes.recents import RecentlyAdded
    from swingmusic.store.albums import AlbumStore
    from swingmusic.store.artists import ArtistStore
    from swingmusic.store.folder import FolderStore
    from swingmusic.store.tracks import TrackStore

    # albums that exist in memory right now: an album whose in-memory state is
    # stale (e.g. a file was dropped, but ``load_albums`` still keeps the old
    # entry) still needs its cover re-checked, since its tags may have changed
    previous_albums = set(AlbumStore.albummap)

    key = str(time())
    TrackStore.load_all_tracks(key)
    AlbumStore.load_albums(key)
    ArtistStore.load_artists(key)
    FolderStore.load_filepaths()

    try:
        RecentlyAdded()
    except Exception as e:  # pragma: no cover - homepage recipe is optional
        log.debug("recents refresh failed: %s", e)

    map_album_colors()
    map_artist_colors()
    map_trackhash_repairs()
    map_scrobble_data()
    map_favorites()

    try:
        Collectives.refresh_images()
    except Exception as e:  # pragma: no cover
        log.debug("collectives refresh failed: %s", e)

    # artwork for new albums: tags -> folder image -> cover provider, cached in
    # the config dir (never in the music folder; works on read-only mounts)
    try:
        from swingmusic.library.album_files import resolve_covers_from_db

        resolve_covers_from_db(recheck=previous_albums)
    except Exception as e:  # pragma: no cover - covers are best effort
        log.warning("cover refresh after scan failed: %s", e)


# ---------------------------------------------------------------------------
# Scanner service (single-flight, background)
# ---------------------------------------------------------------------------


class ScannerService:
    """
    Runs scans one at a time on a background thread and exposes the last
    result / current state.
    """

    def __init__(
        self,
        scan: Callable[..., ScanResult] = scan_library,
        after_scan: Callable[[], None] | None = None,
        walk: Callable[[str], list[str]] | None = None,
        parse: Callable[[str], dict | None] | None = None,
        db: Any = None,
    ):
        self._scan = scan
        self._after_scan = after_scan
        self._walk = walk
        self._parse = parse
        self._db = db
        self._lock = threading.Lock()
        self._thread: threading.Thread | None = None
        self.state = "idle"  # idle | scanning | error
        self.last_result: ScanResult | None = None
        self.last_error: str = ""
        self.started_at: float = 0.0
        self.finished_at: float = 0.0
        # most recent file counters are kept here, independent of ``last_result``
        self.last_counters: dict[str, Any] | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def run_now(self, *, force: bool = False, in_background: bool = True) -> dict:
        """
        Starts a scan. Returns immediately when ``in_background`` is set.
        Raises :class:`ScanInProgress` if a scan is already running.
        """
        with self._lock:
            if self.running:
                raise ScanInProgress("a scan is already running")
            self.state = "scanning"
            self.started_at = time.time()

            if in_background:
                self._thread = threading.Thread(
                    target=self._run, kwargs={"force": force}, name="scan", daemon=True
                )
                self._thread.start()
                return {"status": "started"}

        return self._run(force=force).as_dict() | {"status": "finished"}

    def _run(self, force: bool = False) -> ScanResult:
        try:
            kwargs: dict[str, Any] = {"force": force}
            if self._walk is not None:
                kwargs["walk"] = self._walk
            if self._parse is not None:
                kwargs["parse"] = self._parse
            if self._db is not None:
                kwargs["db"] = self._db

            result = self._scan(**kwargs)
            self.last_result = result
            self.last_counters = result.as_dict()
            self.state = "idle"
            if self._after_scan is not None:
                try:
                    self._after_scan()
                except Exception as e:
                    log.warning("post-scan refresh failed: %s", e)
            return result
        except Exception as e:
            self.state = "error"
            self.last_error = str(e)
            log.exception("scan failed")
            raise
        finally:
            self.finished_at = time.time()

    def wait(self, timeout: float | None = None) -> None:
        if self._thread is not None:
            self._thread.join(timeout)

    def status(self) -> dict[str, Any]:
        return {
            "state": self.state,
            "running": self.running,
            "scanning": self.running,
            "last_error": self.last_error,
            "started_at": int(self.started_at) if self.started_at else 0,
            "finished_at": int(self.finished_at) if self.finished_at else 0,
            "last": self.last_counters,
            "interval_minutes": _configured_interval_minutes(),
        }


_service: ScannerService | None = None
_service_lock = threading.Lock()


def get_scanner_service() -> ScannerService:
    global _service
    with _service_lock:
        if _service is None:
            _service = ScannerService(after_scan=refresh_memory_stores)
            # the service drives the scan; surface its per-file progress in the log
            _service._scan = functools.partial(scan_library, progress=_log_progress)
        return _service


def set_scanner_service(service: ScannerService | None) -> None:
    """Test helper."""
    global _service
    _service = service


def request_scan(force: bool = False, background: bool = True) -> dict:
    """
    Application entry point used by ``POST /api/scan`` and the periodic loop.
    """
    return get_scanner_service().run_now(force=force, in_background=background)


def background_scan(force: bool = False) -> None:
    """
    ASGI/threaded-server safe entry point: starts a scan on a plain thread via
    the global service. Raises :class:`ScanInProgress` when busy.
    """
    get_scanner_service().run_now(force=force, in_background=True)


def _configured_interval_minutes() -> float:
    """The periodic scan interval (``SWINGMUSIC_SCAN_INTERVAL`` / config)."""
    try:
        from swingmusic.periodic_scan import scan_interval_seconds

        return round(scan_interval_seconds() / 60, 1)
    except Exception:
        return float(DEFAULT_SCAN_INTERVAL_MINUTES)


def scan_status() -> dict[str, Any]:
    return get_scanner_service().status()


__all__ = [
    "DEFAULT_SCAN_INTERVAL_MINUTES",
    "ResolvedRoots",
    "SQLAlchemyTrackDb",
    "ScanInProgress",
    "ScanResult",
    "ScannerService",
    "get_scanner_service",
    "refresh_memory_stores",
    "background_scan",
    "ensure_filepath_unique_index",
    "filepath_hash",
    "request_scan",
    "scan_status",
    "resolve_roots",
    "scan_library",
    "set_scanner_service",
    "walk_music_files",
]


def walk_music_files(root: str) -> list[str]:  # re-export for convenience
    return default_walk(root)
