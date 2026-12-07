"""
Server-side lyrics service.

The web client never talks to the internet for lyrics. It calls
``GET /api/lyrics/<track_id>`` and this service answers:

1. ``.lrc`` / ``.rlrc`` sidecar next to the audio file (synced or plain);
2. lyrics stored in the audio tags;
3. a lyrics sidecar of a duplicate file of the same track;
4. plain lyrics from Yandex Music (``/tracks/<id>/supplement``); whatever is
   downloaded is cached, so the next request is served locally. The cache is
   a ``.lrc`` next to the track when the library is writable, otherwise
   ``<CONFIG_DIR>/swingmusic/lyrics/cache/<trackhash>.json``.

When nothing is found the service returns a well-formed empty result with
``status == "not_found"`` (HTTP 200), never an error.

Response shape::

    {"status": "ok" | "not_found",
     "format": "lrc" | "plain",
     "synced": bool,
     "source": "file" | "tags" | "duplicate" | "yandex" | "cache",
     "lines": [{"time": ms, "text": "...", "index": n}]}
"""

from __future__ import annotations

import json
import logging
import os
import re
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Protocol

from swingmusic.lib.lyrics import Lyrics

log = logging.getLogger(__name__)

STATUS_OK = "ok"
STATUS_NOT_FOUND = "not_found"


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class LyricsLine:
    index: int
    text: str
    time: int | None = None

    def as_dict(self) -> dict[str, Any]:
        out: dict[str, Any] = {"index": self.index, "text": self.text}
        if self.time is not None:
            out["time"] = self.time
        return out


@dataclass
class LyricsResult:
    status: str = STATUS_NOT_FOUND
    format: str = "plain"
    synced: bool = False
    source: str = ""
    copyright: str = ""
    lines: list[LyricsLine] = field(default_factory=list)

    def as_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "format": self.format,
            "synced": self.synced,
            "source": self.source,
            "copyright": self.copyright,
            "lines": [line.as_dict() for line in self.lines],
        }


@dataclass
class LyricsTrack:
    """
    The minimum information the service needs about a track.
    """

    trackhash: str
    filepath: str
    artists: str = ""
    title: str = ""
    album: str = ""
    duration: int = 0
    copyright: str = ""
    extra: dict | None = None
    # folder / album hashes when known (the web client's ids use the folder)
    pathhash: str = ""
    albumhash: str = ""


def is_absolute_path(value: str) -> bool:
    return os.path.isabs(value) or value.startswith("$home/")


def clean_pathhash(pathhash: str | None) -> str:
    """
    The web client's ``image`` is ``<pathhash>.webp?pathhash=<pathhash>``; the
    id used in ``/api/lyrics/<pathhash>/<file>`` is the bare hash.
    """
    value = (pathhash or "").strip()
    # ``<hash>.webp?pathhash=<hash>`` -> ``<hash>``
    match = re.search(r"[?&]pathhash=([^&/]+)", value)
    if match:
        return match.group(1)
    value = value.split("?")[0]
    if value.lower().endswith(".webp"):
        value = value[: -len(".webp")]
    return value


def _hashes_of(track) -> set[str]:
    """Folder / album / track hashes of a track (LyricsTrack or Track)."""
    values = {
        getattr(track, "pathhash", ""),
        getattr(track, "albumhash", ""),
        getattr(track, "trackhash", ""),
    }
    return {v for v in values if v}


def _folder_hash(filepath: str) -> str:
    from swingmusic.library.scanner import filepath_hash

    return filepath_hash(os.path.dirname(filepath).rstrip("/") + "/")


def find_by_pathhash(
    tracks: list[LyricsTrack], pathhash: str | None, name: str | None = None
) -> LyricsTrack | None:
    """
    Finds a track by the client's ``pathhash`` (optionally narrowed by file
    name), so the web client can ask using the same ids it already has.
    """
    raw = (pathhash or "").strip()
    pathhash = clean_pathhash(raw)
    if not pathhash:
        return None

    # hashes of the folders of all known tracks, computed once per call
    by_folder: dict[str, list[LyricsTrack]] = {}
    for t in tracks:
        folder_hash = getattr(t, "pathhash", "") or _folder_hash(t.filepath)
        by_folder.setdefault(folder_hash, []).append(t)

    matches = by_folder.get(pathhash)
    if not matches:
        # a LyricsTrack only knows the file: hash its folder
        matches = [t for t in tracks if _folder_hash(t.filepath) == pathhash]
    if not matches:
        # the lookup found nothing else: an album hash or trackhash names a
        # track as well
        matches = [t for t in tracks if _hashes_of(t) & {pathhash}]
    if not matches and raw != pathhash:
        # the id may carry the folder hash in a query string
        # (``<albumhash>.webp?pathhash=<folder>``)
        wanted = raw.split("?")[0]
        matches = [t for t in tracks if _hashes_of(t) & {wanted}]

    if name:
        named = [t for t in matches if os.path.basename(t.filepath) == name]
        if named:
            matches = named

    return matches[0] if len(matches) == 1 else None


class YandexLyricsProvider(Protocol):
    def search_tracks(self, text: str, limit: int = 10) -> list[dict]: ...

    def supplement_lyrics(self, track_id: str) -> str: ...


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def build_result(lyrics: Lyrics, source: str, copyright: str = "") -> LyricsResult:
    if not lyrics:
        return LyricsResult()

    if lyrics.is_synced:
        items = lyrics.format_synced_lyrics()
        lines = [
            LyricsLine(index=i, text=str(item["text"]), time=int(item["time"]))
            for i, item in enumerate(items)
        ]
        return LyricsResult(
            status=STATUS_OK,
            format="lrc",
            synced=True,
            source=source,
            copyright=copyright,
            lines=lines,
        )

    texts = lyrics.format_unsynced_lyrics()
    lines = [LyricsLine(index=i, text=str(t)) for i, t in enumerate(texts)]
    return LyricsResult(
        status=STATUS_OK,
        format="plain",
        synced=False,
        source=source,
        copyright=copyright,
        lines=lines,
    )


def read_sidecar(filepath: str) -> tuple[Lyrics, str] | None:
    """
    Reads ``<file>.lrc`` or ``<file>.rlrc`` next to the track.
    """
    track = Path(filepath)
    for suffix in (".lrc", ".rlrc"):
        path = track.with_suffix(suffix)
        try:
            if path.is_file():
                text = path.read_text(encoding="utf-8-sig", errors="replace")
                return Lyrics(text), str(path)
        except OSError:
            continue
    return None


def lyrics_from_extra(extra: dict | None) -> Lyrics | None:
    if not extra:
        return None
    value = extra.get("lyrics")
    if isinstance(value, list):
        value = value[0] if value else None
    if isinstance(value, str) and value.strip():
        return Lyrics(value)
    return None


# ---------------------------------------------------------------------------
# Matching
# ---------------------------------------------------------------------------


def _norm(text: str) -> str:
    import unicodedata

    text = unicodedata.normalize("NFKC", (text or "").lower())
    return "".join(ch for ch in text if ch.isalnum() or ch.isspace()).strip()


def match_yandex_result(track: LyricsTrack, results: list[dict]) -> dict | None:
    """
    Picks the best search result whose normalised title matches the track and
    whose duration is within 15 seconds (when both are known).
    """
    wanted_title = _norm(track.title)
    if not wanted_title:
        return None

    best, best_score = None, -1.0
    for item in results:
        if _norm(item.get("title") or "") != wanted_title:
            continue
        score = 0.0
        artist = _norm(item.get("artist") or "")
        if artist and artist == _norm(track.artists):
            score += 10
        duration = int(item.get("duration") or 0)
        if duration and track.duration:
            diff = abs(duration - int(track.duration))
            if diff > 15:
                continue
            score += 5 - diff / 5
        if score > best_score:
            best, best_score = item, score
    return best


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


class LyricsCache:
    """
    Fallback cache used when the file is not writable (read-only library).
    Stored in the config directory.
    """

    def __init__(self, root: Path | None = None):
        self._root = root

    @property
    def root(self) -> Path:
        if self._root is not None:
            return self._root
        from swingmusic.settings import Paths

        return Paths().lyrics_cache_path

    def path_for(self, key: str) -> Path:
        safe = "".join(ch for ch in key if ch.isalnum() or ch in "-_") or "unknown"
        return self.root / f"{safe}.json"

    def get(self, key: str) -> Lyrics | None:
        try:
            data = json.loads(self.path_for(key).read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        text = data.get("lyrics") or ""
        return Lyrics(text) if text.strip() else None

    def put(self, key: str, text: str, source: str = "yandex") -> bool:
        try:
            self.root.mkdir(parents=True, exist_ok=True)
            path = self.path_for(key)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(
                json.dumps({"lyrics": text, "source": source}, ensure_ascii=False),
                encoding="utf-8",
            )
            os.replace(tmp, path)
            return True
        except OSError as e:
            log.debug("lyrics cache write failed: %s", e)
            return False

    def clear(self) -> None:
        import shutil

        shutil.rmtree(self.root, ignore_errors=True)


_default_cache: LyricsCache | None = None
_default_provider: Callable[[], YandexLyricsProvider | None] | None = None
_lock = threading.Lock()


def set_cache(cache: LyricsCache | None) -> None:
    global _default_cache
    _default_cache = cache


def get_cache() -> LyricsCache:
    global _default_cache
    if _default_cache is None:
        _default_cache = LyricsCache()
    return _default_cache


def set_provider_factory(factory: Callable[[], YandexLyricsProvider | None] | None) -> None:
    """Override how a Yandex provider is obtained (tests inject fakes)."""
    global _default_provider
    _default_provider = factory


def get_provider() -> YandexLyricsProvider | None:
    if _default_provider is not None:
        return _default_provider()
    from swingmusic.library import yandex

    if not yandex.is_configured():
        return None
    return yandex.YandexClient()


# ---------------------------------------------------------------------------
# File writing
# ---------------------------------------------------------------------------


def library_is_writable(filepath: str) -> bool:
    """
    Whether a sidecar may be written next to ``filepath``.

    ``os.access`` follows the effective uid: as root it reports every folder
    as writable, even a ``-w`` mounted library, so the permission bits are
    checked as well (a folder at ``0555`` is read-only for everyone).
    """
    folder = os.path.dirname(filepath)
    if not os.access(folder, os.W_OK):
        return False

    try:
        mode = os.stat(folder).st_mode
    except OSError:
        return False

    return bool(mode & 0o222)


def write_sidecar(filepath: str, text: str) -> Path | None:
    """
    Writes ``<track>.lrc`` next to the track, never overwriting an existing
    sidecar (a user-made synced file always wins). Returns the path or None.
    """
    target = Path(filepath).with_suffix(".lrc")
    if target.exists():
        return None
    try:
        # a unique temp name, replaced atomically (concurrent requests)
        # "<name>" -> "<name>.lrc.tmp"
        tmp = target.parent / (target.name + ".tmp")
        tmp.write_text(text, encoding="utf-8")
        os.replace(tmp, target)
        return target
    except OSError as e:
        log.info("lyrics: sidecar not written (%s): %s", target, e)
        try:
            tmp.unlink()
        except OSError:
            pass
        return None


def _db_cache():
    """The database-backed cache (see ``db/lyricscache.py``); never raises."""
    try:
        from swingmusic.db.lyricscache import LyricsCacheTable

        return LyricsCacheTable
    except Exception:  # pragma: no cover - only if the db package is broken
        return None


def read_cached(trackhash: str) -> Lyrics | None:
    """Previously fetched lyrics: config-dir cache, then the database."""
    cached = get_cache().get(trackhash)
    if cached:
        return cached

    table = _db_cache()
    if table is None:
        return None

    text = table.get(trackhash)
    return Lyrics(text) if text and text.strip() else None


def store_fetched(track: LyricsTrack, text: str) -> str:
    """
    Persists fetched lyrics. Returns where they went:

    * ``file`` -- a ``.lrc`` sidecar next to the track (writable library, or
      the sidecar already existed);
    * ``db`` -- the read-only library: stored in the ``lyrics_cache`` table;
    * ``cache`` -- last resort, a file in the config dir.
    """
    if library_is_writable(track.filepath):
        if Path(track.filepath).with_suffix(".lrc").exists():
            # a sidecar appeared meanwhile (user or earlier fetch): keep it
            return "file"
        if write_sidecar(track.filepath, text) is not None:
            return "file"
    else:
        table = _db_cache()
        if table is not None and table.put(track.trackhash, text):
            return "db"

    get_cache().put(track.trackhash, text)
    return "cache"


# ---------------------------------------------------------------------------
# Main entry point
# ---------------------------------------------------------------------------


def get_lyrics(
    track: LyricsTrack,
    *,
    duplicates: list[LyricsTrack] | None = None,
    allow_online: bool = True,
    provider: YandexLyricsProvider | None = None,
) -> LyricsResult:
    """
    Resolves lyrics for ``track`` following the documented precedence.
    """
    copyright_ = track.copyright or ""

    # 1. sidecar next to the file
    sidecar = read_sidecar(track.filepath)
    if sidecar is not None:
        lyrics, _path = sidecar
        if lyrics:
            return build_result(lyrics, "file", copyright_)

    # 2. embedded in tags / extra
    from_tags = lyrics_from_extra(track.extra)
    if from_tags:
        return build_result(from_tags, "tags", copyright_)

    # 3. sidecar of a duplicate
    for dup in duplicates or []:
        sidecar = read_sidecar(dup.filepath)
        if sidecar is not None and sidecar[0]:
            return build_result(sidecar[0], "duplicate", copyright_)

    # 4. previously fetched cache (config dir, then the database for RO libraries)
    cached = read_cached(track.trackhash)
    if cached:
        return build_result(cached, "cache", copyright_)

    # 5. Yandex Music
    if not allow_online:
        return LyricsResult()

    with _lock:
        provider = provider if provider is not None else get_provider()
        if provider is None:
            return LyricsResult()

        try:
            fetched = fetch_from_yandex(track, provider)
        except Exception as e:  # network problems must not surface as 500
            log.warning("lyrics: Yandex lookup failed for %s: %s", track.title, e)
            fetched = ""

        if not fetched.strip():
            return LyricsResult()

        store_fetched(track, fetched)
        return build_result(Lyrics(fetched), "yandex", copyright_)


def fetch_from_yandex(track: LyricsTrack, provider: YandexLyricsProvider) -> str:
    query = f"{track.artists} {track.title}".strip()
    if not query:
        return ""

    results = provider.search_tracks(query, limit=10)
    best = match_yandex_result(track, results)
    if best is None:
        return ""

    text = provider.supplement_lyrics(best["id"])
    return (text or "").strip()


__all__ = [
    "LyricsCache",
    "LyricsLine",
    "LyricsResult",
    "LyricsTrack",
    "fetch_from_yandex",
    "clean_pathhash",
    "find_by_pathhash",
    "is_absolute_path",
    "get_cache",
    "get_lyrics",
    "get_provider",
    "library_is_writable",
    "match_yandex_result",
    "read_cached",
    "set_cache",
    "set_provider_factory",
    "store_fetched",
    "write_sidecar",
]
