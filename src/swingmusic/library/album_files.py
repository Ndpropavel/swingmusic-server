"""
Helpers that describe an album's files for the cover / lyrics services.
"""

from __future__ import annotations

import os

from swingmusic.library.covers import AlbumFile


def album_files_for(albumhash: str) -> list[AlbumFile]:
    """
    Returns the files of the album from the in-memory store. Empty when the
    album is unknown (e.g. not yet loaded).
    """
    from swingmusic.store.albums import AlbumStore
    from swingmusic.store.tracks import TrackStore

    entry = AlbumStore.albummap.get(albumhash)
    if entry is None:
        return []

    tracks = TrackStore.get_tracks_by_trackhashes(entry.trackhashes)
    files: list[AlbumFile] = []

    for track in tracks:
        try:
            stat = os.stat(track.filepath)
            mtime, size = stat.st_mtime, stat.st_size
        except OSError:
            mtime, size = float(track.last_mod or 0), 0

        files.append(
            AlbumFile(
                filepath=track.filepath,
                mtime=mtime,
                size=size,
                artist=", ".join(a["name"] for a in track.artists),
                title=track.title,
                album=track.album,
            )
        )

    return files


def album_files_from_rows(tracks: list) -> list[AlbumFile]:
    """
    Describes tracks straight from database rows (used right after a scan,
    before the in-memory stores are reloaded). Works on read-only libraries.
    """
    files: list[AlbumFile] = []
    for track in tracks:
        try:
            stat = os.stat(track.filepath)
            mtime, size = stat.st_mtime, stat.st_size
        except OSError:
            mtime, size = float(getattr(track, "last_mod", 0) or 0), 0

        files.append(
            AlbumFile(
                filepath=track.filepath,
                mtime=mtime,
                size=size,
                artist=track.artists
                if isinstance(track.artists, str)
                else ", ".join(a.get("name", "") for a in (track.artists or [])),
                title=track.title,
                album=track.album,
            )
        )
    return files


def resolve_covers_from_db(
    allow_online: bool = True, provider=None, recheck: set[str] | None = None
) -> int:
    """
    Builds the cover cache for every album that has no cached cover yet,
    reading album rows from the database. Runs after each library scan so new
    albums (SoundCloud / Yandex files without embedded art) get artwork from
    a folder image or the cover provider. Returns the number of albums for
    which a cover was resolved.

    :param recheck: album hashes that are checked even when a cached cover
        exists (the scan knows which albums it touched; the cache itself
        decides whether the cover is still current, see ``covers.resolve``).
    """
    from collections import defaultdict

    from sqlalchemy import select

    from swingmusic.db.engine import DbEngine
    from swingmusic.db.libdata import TrackTable
    from swingmusic.library.covers import default_cache, resolve_album_cover

    cache = default_cache()
    with DbEngine.manager() as conn:
        rows = conn.execute(
            select(
                TrackTable.albumhash,
                TrackTable.filepath,
                TrackTable.artists,
                TrackTable.album,
                TrackTable.title,
                TrackTable.last_mod,
            )
        ).all()

    by_album: dict[str, list] = defaultdict(list)
    for row in rows:
        by_album[row.albumhash].append(row)

    resolved = 0
    for albumhash in recheck or ():
        if albumhash not in by_album:
            by_album[albumhash] = []

    for albumhash, album_rows in by_album.items():
        if cache.read_meta(albumhash) is not None and albumhash not in (recheck or ()):
            continue
        try:
            files = album_files_from_rows(album_rows)
            if resolve_album_cover(
                albumhash,
                files,
                allow_online=allow_online,
                cache=cache,
                provider=provider,
            ):
                resolved += 1
        except Exception as e:  # a broken cover never breaks indexing
            import logging

            logging.getLogger(__name__).warning(
                "cover resolve failed for album %s: %s", albumhash, e
            )
    return resolved


def album_files_of_paths(filepaths: list[str]) -> list[AlbumFile]:
    """
    Describes raw file paths (used by tests and the dropbox).
    """
    files = []
    for filepath in filepaths:
        try:
            stat = os.stat(filepath)
            mtime, size = stat.st_mtime, stat.st_size
        except OSError:
            mtime, size = 0.0, 0
        files.append(AlbumFile(filepath=filepath, mtime=mtime, size=size))
    return files
