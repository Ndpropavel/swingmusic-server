"""
De-duplication for dropbox jobs.

Matching key: normalised ``(artist, title)`` -- lowercased, ``(feat. ...)``
removed, punctuation stripped, whitespace collapsed. Perturbed versions
(``remix``, ``speed up``, ``sped up``, ``slowed``, ``nightcore``, ``extended
mix`` ...) are a *different* track and must not be merged with the original, so
their markers stay in the key.

Two checks are made:

* against the existing library (track rows of the server database);
* inside the same job (the same track listed twice in a playlist).
"""

from __future__ import annotations

import os
import re
import sqlite3
import unicodedata
from pathlib import Path
from typing import Iterable

FEAT_RE = re.compile(r"[\(\[]\s*(feat|ft|при\s*уч)\.?[^\)\]]*[\)\]]", re.IGNORECASE)
# bare "... feat. X" / "... ft. X" / "... при уч. X" suffixes without brackets
FEAT_TAIL_RE = re.compile(r"\s+(feat\.?|ft\.?|при\s*уч\.?)\s.*$", re.IGNORECASE)

# markers that make a track a distinct version -- never strip them
VERSION_TOKENS = (
    "remix",
    "rmx",
    "speed up",
    "sped up",
    "speedup",
    "slowed",
    "nightcore",
    "extended",
    "acoustic",
    "instrumental",
    "live",
    "cover",
)

AUDIO_EXTENSIONS = (".mp3", ".m4a", ".flac", ".ogg", ".opus", ".wav", ".aac", ".alac", ".aiff")


def normalize(text: str | None) -> str:
    """
    Lowercase, strip ``(feat. X)``, remove punctuation, collapse spaces.
    """
    s = (text or "").lower()
    s = unicodedata.normalize("NFKC", s)
    s = FEAT_RE.sub(" ", s)
    s = FEAT_TAIL_RE.sub(" ", s)
    s = re.sub(r"[^\w\s]", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s


def track_key(artist: str | None, title: str | None) -> str:
    return f"{normalize(artist)}|{normalize(title)}"


def stem_key(path: str) -> str:
    """
    Fallback identity for files without tags: ``<folder>|<filename>``.
    """
    base = os.path.splitext(os.path.basename(path))[0]
    base = re.sub(r"^\d+\s*[-.]\s*", "", base)
    parent = os.path.basename(os.path.dirname(path))
    return track_key(parent, base)


def library_keys_from_paths(paths: Iterable[str]) -> set[str]:
    return {stem_key(p) for p in paths if p.lower().endswith(AUDIO_EXTENSIONS)}


def library_keys_from_sqlite(db_path: str | os.PathLike) -> set[str]:
    """
    Reads (artists, title) from the server database, read-only.
    Returns an empty set when the database cannot be opened.
    """
    path = Path(db_path)
    if not path.is_file():
        return set()

    keys: set[str] = set()
    try:
        con = sqlite3.connect(f"file:{path}?mode=ro", uri=True, timeout=5)
        try:
            for artists, title in con.execute("select artists, title from track"):
                # a library row may hold several artists separated by ";"
                first = (artists or "").split(";")[0].strip()
                keys.add(track_key(first, title))
                keys.add(track_key(artists, title))
        finally:
            con.close()
    except sqlite3.Error:
        return keys
    return keys


def wal_sidecar_paths(db_path: str | os.PathLike) -> list[str]:
    return [f"{db_path}-wal", f"{db_path}-shm"]


class Deduper:
    """
    Decides whether a candidate track should be downloaded.
    """

    def __init__(self, library_keys: Iterable[str] = (), library_paths: Iterable[str] = ()):
        self.library = set(library_keys) | library_keys_from_paths(library_paths)
        self.seen: set[str] = set()
        self.now_in_library: set[str] = set()

    @classmethod
    def from_db(cls, db_path: str | os.PathLike) -> "Deduper":
        return cls(library_keys=library_keys_from_sqlite(db_path))

    def check(self, artist: str, title: str) -> tuple[bool, str]:
        key = track_key(artist, title)
        if key in self.now_in_library:
            return False, "duplicate in this job"
        if key in self.library:
            return False, "already in library"
        if key in self.seen:
            return False, "duplicate in this job"
        self.seen.add(key)
        return True, ""

    def add(self, artist: str, title: str) -> None:
        """Registers a successfully downloaded track."""
        self.now_in_library.add(track_key(artist, title))


__all__ = [
    "AUDIO_EXTENSIONS",
    "Deduper",
    "VERSION_TOKENS",
    "library_keys_from_paths",
    "library_keys_from_sqlite",
    "normalize",
    "stem_key",
    "track_key",
]
