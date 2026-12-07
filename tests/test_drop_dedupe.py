"""
Dropbox de-duplication rules (DROPBOX_SPEC.md): normalised (artist, title),
library + in-job, remixes/speed-ups are distinct tracks.
"""

import sqlite3

from swingmusic.library.drop.dedupe import (
    Deduper,
    library_keys_from_paths,
    library_keys_from_sqlite,
    normalize,
    track_key,
)


def test_normalize_lowercases_strips_feat_and_punctuation():
    assert normalize("The Weeknd (feat. Daft Punk)") == "the weeknd"
    assert normalize("  Hello,   World!! ") == "hello world"
    assert normalize("Track [ft. X]") == "track"
    assert normalize("Song (При уч. Гуфа)") == "song"


def test_key_ignores_feat_and_punctuation():
    assert track_key("Artist", "Song (feat. X)") == track_key("artist", "SONG")


def test_remix_and_speed_up_are_distinct():
    base = track_key("Artist", "Song")
    assert base != track_key("Artist", "Song (Speed Up)")
    assert base != track_key("Artist", "Song (Remix)")
    assert track_key("A", "Song - Remix") != track_key("A", "Song")
    assert track_key("A", "Song (Slowed)") != base
    assert track_key("A", "Song (Nightcore)") != base


def test_library_paths_fallback_keys(tmp_path):
    paths = [str(tmp_path / "Some Artist" / "01 - My Song.mp3"), str(tmp_path / "notes.txt")]
    keys = library_keys_from_paths(paths)
    assert keys == {track_key("Some Artist", "My Song")}


def test_library_sqlite_keys(tmp_path):
    db = tmp_path / "swingmusic.db"
    con = sqlite3.connect(db)
    con.execute("CREATE TABLE track (artists TEXT, title TEXT)")
    con.executemany(
        "INSERT INTO track VALUES (?, ?)",
        [("Artist", "Song (feat. Nobody)"), ("Other; Second", "Track")],
    )
    con.commit()
    con.close()

    keys = library_keys_from_sqlite(db)
    assert track_key("Artist", "Song") in keys
    assert track_key("Other", "Track") in keys


def test_missing_db_is_not_an_error(tmp_path):
    assert library_keys_from_sqlite(tmp_path / "nope.db") == set()


def test_deduper_library_and_job():
    dedup = Deduper(library_keys={track_key("Artist", "Existing")})

    ok, reason = dedup.check("Artist", "Existing")
    assert (ok, reason) == (False, "already in library")

    ok, _ = dedup.check("Artist", "Fresh")
    assert ok

    ok, reason = dedup.check("artist", "fresh!!")
    assert (ok, reason) == (False, "duplicate in this job")


def test_deduper_adds_downloaded_tracks():
    dedup = Deduper()
    assert dedup.check("A", "B")[0]
    dedup.add("A", "B")
    assert dedup.check("A", "B") == (False, "duplicate in this job")


def test_deduper_from_paths():
    dedup = Deduper(library_paths=["/music/Artist/Title.mp3"])
    assert dedup.check("Artist", "Title")[0] is False
