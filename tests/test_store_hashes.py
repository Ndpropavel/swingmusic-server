"""
The in-memory trackhash of a reloaded track must equal the one stored in the
database (and computed by the tag parser). ``Track.__post_init__`` used to
recompute it after artist splits / configured name mappings, so after a
restart ``TrackStore.get_track(trackhash)`` silently missed every such track
(lyrics, favorites and stream lookups by trackhash then failed).
"""

from tests.helpers.audio import jpeg_bytes, write_mp3_with_id3
from swingmusic.library.scanner import scan_library


from swingmusic.library.scanner import filepath_hash


def _reload():
    from swingmusic.store.tracks import TrackStore

    TrackStore.load_all_tracks("reload-test")
    return {t.filepath: t for t in TrackStore.get_flat_list()}


def test_reloaded_trackhash_matches_the_database(env):
    """
    Without configured artist mappings the loaded hash is identical to the
    stored one, so hash-keyed lookups keep working across restarts.
    """
    from swingmusic.db.libdata import TrackTable

    write_mp3_with_id3(env.music / "A" / "x.mp3", "Song", "Artist", album="Album")
    write_mp3_with_id3(env.music / "B" / "y.mp3", "Other", "Band", album="Album", cover=jpeg_bytes())
    scan_library()

    stored = {t.filepath: t.trackhash for t in TrackTable.get_all()}
    scan_library(force=True)
    stored = {t.filepath: t.trackhash for t in TrackTable.get_all()}
    reloaded = _reload()

    assert set(reloaded) == set(stored)
    for filepath, track in reloaded.items():
        assert track.trackhash == stored[filepath], filepath


def test_configured_name_mapping_does_not_break_hash_lookups(env):
    """
    The hash is derived from the raw tags: artist splits and configured name
    mappings must not be re-hashed into it, otherwise the in-memory hash no
    longer matches the stored ``trackhash`` (formerly ``filepath_hash``) and
    every lookup by trackhash (lyrics, stream, favorites) silently misses.
    """
    from swingmusic.db.libdata import TrackTable
    from swingmusic.store.tracks import TrackStore

    write_mp3_with_id3(env.music / "A" / "x.mp3", "Song", "Artist", album="Album")
    write_mp3_with_id3(env.music / "B" / "y.mp3", "Other", "Band", album="Album")
    scan_library()

    # e.g. the onboarding artist separator: "Artist" -> "Art" + "Band"
    env.config.artistSeparators = ["ist"]
    stored = {t.filepath: t.trackhash for t in TrackTable.get_all()}

    TrackStore.load_all_tracks("mapped")
    loaded = {t.filepath: t for t in TrackStore.get_flat_list()}
    assert set(loaded) == set(stored)

    for filepath, track in loaded.items():
        if track.title == "Song":
            assert [a["name"] for a in track.artists] == ["Art"], "mapping applied"
        assert track.trackhash == stored[filepath], (filepath, track.title, track.artists)
        assert track.trackhash == filepath_hash(filepath)
        assert TrackStore.get_track(track.trackhash) is not None


def test_reload_keeps_duplicates_grouped(env):
    write_mp3_with_id3(env.music / "x.mp3", "Same", "Artist", album="Album")
    write_mp3_with_id3(env.music / "y.mp3", "Same", "Artist", album="Album")
    scan_library()

    from swingmusic.store.tracks import TrackStore

    assert len(_reload()) == 2
    groups = [g for g in TrackStore.trackhashmap.values()]
    assert sum(len(g.tracks) for g in groups) == 2


def test_identically_tagged_files_get_distinct_hashes(env):
    write_mp3_with_id3(env.music / "Album" / "01.mp3", "Intro", "Artist", album="Album")
    write_mp3_with_id3(env.music / "Album" / "02.mp3", "Intro", "Artist", album="Album")
    scan_library()

    from swingmusic.db.libdata import TrackTable

    hashes = {t.filepath: t.trackhash for t in TrackTable.get_all()}
    assert len(hashes) == 2
    assert len(set(hashes.values())) == 2
    for filepath, trackhash in hashes.items():
        print("HASH", filepath, trackhash, filepath_hash(filepath))
        assert trackhash == filepath_hash(filepath)
