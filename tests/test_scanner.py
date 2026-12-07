"""
Scanner tests: real sqlite file, real temp music directory, real tag parsing
(TinyTag via mutagen-written ID3 tags). Cover provider is a fake.
"""

import os
import time

import pytest

from swingmusic.library import scanner as scanner_mod
from swingmusic.library.scanner import (
    ScanInProgress,
    ScannerService,
    resolve_roots,
    scan_library,
)
from tests.helpers.audio import png_bytes, write_mp3_with_id3


def make_song(folder, name, artist="Artist", title="Song", album="Album", cover=None):
    return write_mp3_with_id3(
        folder / f"{name}.mp3", title=title, artist=artist, album=album, cover=cover
    )


def rows(db):
    from swingmusic.library.scanner import SQLAlchemyTrackDb

    return dict(SQLAlchemyTrackDb().all_rows())


@pytest.fixture()
def fake_cover(monkeypatch):
    from swingmusic.library import covers

    covers.set_online_provider(lambda artist, title, album: png_bytes())
    return covers


def test_scan_adds_new_files(env, db, fake_cover):
    make_song(env.music, "a", title="First")
    make_song(env.music / "sub", "b", title="Second")

    result = scan_library()

    assert result.added == 2
    assert result.failed == 0
    assert result.removed == 0
    assert db.count() == 2


def test_scan_is_incremental_by_mtime(env, db, fake_cover):
    song = make_song(env.music, "a")
    scan_library()
    first = rows(db)

    # unchanged file: not parsed again
    calls = []

    def parse(path):
        calls.append(path)
        raise AssertionError("unchanged file must not be re-parsed")

    result = scan_library(parse=parse)
    assert result.unchanged == 1
    assert result.added == 0

    # touched file: re-parsed, row refreshed with the new mtime
    os.utime(song, (time.time() + 10, time.time() + 10))
    result = scan_library()
    assert result.updated == 1
    assert rows(db)[song.as_posix()] == round(os.path.getmtime(song))
    assert rows(db)[song.as_posix()] != first[song.as_posix()]


def test_scan_removes_phantom_rows_after_delete(env, db, fake_cover):
    a = make_song(env.music, "a")
    b = make_song(env.music, "b")
    scan_library()
    assert db.count() == 2

    b.unlink()
    result = scan_library()

    assert result.removed == 1
    assert db.count() == 1
    assert a.as_posix() in rows(db)


def test_scan_removes_phantom_rows_after_rename(env, db, fake_cover):
    old = make_song(env.music, "old", title="Old title")
    scan_library()

    new = env.music / "new.mp3"
    os.rename(old, new)
    result = scan_library()

    assert result.removed == 1
    assert result.added == 1
    assert set(rows(db)) == {new.as_posix()}


def test_read_only_library_is_indexed_and_nothing_is_written(env, db, fake_cover):
    make_song(env.music, "a")
    os.chmod(env.music, 0o555)
    try:
        result = scan_library()
        files = sorted(p.name for p in env.music.iterdir())
    finally:
        os.chmod(env.music, 0o755)

    assert result.added == 1
    assert db.count() == 1
    # no sidecar / thumbnail files were created in the library
    assert files == ["a.mp3"]
    # but a cover was cached in the config directory
    album_cards = list((env.paths.covers_path / "cards").glob("*.webp"))
    assert album_cards == []
    from swingmusic.library.album_files import album_files_of_paths
    from swingmusic.library.covers import default_cache, resolve_album_cover

    albumhash = next(iter(rows(db))).replace("/", "")
    from swingmusic.library.covers import file_key

    albumhash = file_key(albumhash)
    assert resolve_album_cover(
        albumhash, album_files_of_paths(list(rows(db))), cache=default_cache()
    )
    assert list((env.paths.covers_path / "cards").glob("*.webp"))
    assert sorted(p.name for p in env.music.iterdir()) == ["a.mp3"]


def test_duplicate_filepath_rows_are_collapsed(env, db, fake_cover):
    """
    A legacy database may hold two rows for the same path (older versions
    inserted without de-duplication). One scan must leave a single row.
    """
    song = make_song(env.music, "a")
    scan_library()

    # simulate a legacy duplicate row, bypassing the unique index
    from sqlalchemy import text

    from swingmusic.db.engine import DbEngine

    with DbEngine.manager(commit=True) as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_track_filepath"))
        conn.execute(
            text(
                "INSERT INTO track (album, albumartists, albumhash, artists, bitrate, copyright,"
                " date, disc, duration, filepath, folder, genres, last_mod, title, track, trackhash,"
                " lastplayed, playcount, playduration, extra) SELECT album, albumartists, albumhash,"
                " artists, bitrate, copyright, date, disc, duration, filepath, folder, genres,"
                " last_mod + 1, title, track, trackhash, lastplayed, playcount, playduration, extra"
                " FROM track WHERE filepath = :fp"
            ),
            {"fp": song.as_posix()},
        )

    assert row_count(song) == 2

    scan_library()

    assert row_count(song) == 1
    assert has_filepath_index()


def has_filepath_index():
    from sqlalchemy import text

    from swingmusic.db.engine import DbEngine

    with DbEngine.manager() as conn:
        return bool(
            conn.execute(
                text(
                    "SELECT name FROM sqlite_master WHERE type='index' AND name='ix_track_filepath'"
                )
            ).fetchall()
        )


def row_count(song):
    from sqlalchemy import func, select

    from swingmusic.db.engine import DbEngine
    from swingmusic.db.libdata import TrackTable

    with DbEngine.manager() as conn:
        return conn.execute(
            select(func.count()).where(TrackTable.filepath == song.as_posix())
        ).scalar()


def assert_duplicates_go_away(song):
    assert row_count(song) == 1


def test_scan_does_not_wipe_library_when_mount_is_gone(env, db, fake_cover):
    make_song(env.music, "a")
    scan_library()
    assert db.count() == 1

    roots = resolve_roots([str(env.music) + "-missing"])
    result = scan_library(root_dirs=[str(env.music) + "-missing"])

    assert roots.missing
    assert result.removed == 0
    assert db.count() == 1


def test_scan_force_reparses_everything(env, db, fake_cover):
    make_song(env.music, "a")
    scan_library()

    calls = []

    def parse(path):
        calls.append(path)
        return None

    result = scan_library(parse=parse, force=True)
    assert calls
    assert result.failed == 1


def test_scan_skips_unparsable_file_without_failing(env, db, fake_cover):
    (env.music / "broken.mp3").write_bytes(b"not audio at all")
    make_song(env.music, "good")

    result = scan_library()

    assert result.added + result.failed == 2
    assert db.count() >= 1


def test_hostile_filename_does_not_break_sql(env, db, fake_cover):
    weird = make_song(env.music, 'it\'s "quoted" ; DROP TABLE track; --', title="It's")
    result = scan_library()
    assert result.added == 1
    assert weird.as_posix() in rows(db)


def test_scanner_service_is_single_flight(env, db, fake_cover):
    make_song(env.music, "a")
    gate = {}

    def slow_scan(**kwargs):
        gate["entered"] = True
        while not gate.get("release"):
            time.sleep(0.01)
        return scanner_mod.ScanResult(added=0)

    service = ScannerService(scan=slow_scan)
    service.run_now()
    with pytest.raises(ScanInProgress):
        service.run_now()

    gate["release"] = True
    service.wait(timeout=5)
    assert service.state == "idle"
    assert service.status()["last"]["added"] == 0


def test_scanner_service_runs_scan_and_reports(env, db, fake_cover):
    make_song(env.music, "a")
    service = ScannerService()
    out = service.run_now(in_background=False)
    assert out["added"] == 1
    assert service.status()["last"]["added"] == 1


def test_legacy_indexer_does_not_wipe_library_when_mount_is_gone(env, db, fake_cover):
    """IndexTracks (the old indexing path) must not delete rows when a
    configured root disappears -- e.g. an unmounted drive or offline share."""
    from swingmusic.lib.tagger import IndexTracks
    from swingmusic.store.tracks import TrackStore

    make_song(env.music, "a")
    make_song(env.music, "b")
    scan_library()
    assert db.count() == 2
    TrackStore.load_all_tracks("legacy-guard")

    # point the config at a root that no longer exists, then run the old path
    from swingmusic.config import UserConfig

    UserConfig().rootDirs = [str(env.music) + "-missing"]
    try:
        IndexTracks()
        assert db.count() == 2
    finally:
        UserConfig().rootDirs = [str(env.music)]


def test_legacy_trigger_scan_uses_guarded_scanner(env, db, fake_cover, monkeypatch):
    """The deprecated trigger-scan endpoints must delegate to the guarded
    scanner rather than the unguarded IndexTracks path."""
    calls = []

    def fake_background_scan(force=False):
        calls.append(force)

    monkeypatch.setattr(
        "swingmusic.library.scanner.background_scan",
        fake_background_scan,
        raising=True,
    )

    from swingmusic.api.settings import _trigger_library_scan

    assert _trigger_library_scan(full_scan=False)["msg"] == "Scan triggered!"
    assert _trigger_library_scan(full_scan=True)["msg"] == "Scan triggered!"
    assert calls == [False, True]


def test_legacy_trigger_scan_reports_running_scanner(env, monkeypatch):
    from swingmusic.library.scanner import ScanInProgress

    def busy_background_scan(force=False):
        raise ScanInProgress("a scan is already running")

    monkeypatch.setattr(
        "swingmusic.library.scanner.background_scan", busy_background_scan, raising=True
    )

    from swingmusic.api.settings import _trigger_library_scan

    # busy is not an error for the legacy client: it already asked for a scan
    assert _trigger_library_scan(full_scan=False)["msg"] == "Scan already running!"
