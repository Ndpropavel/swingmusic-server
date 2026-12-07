"""
Startup scan (files present before the first start) and cover warm-up after a
scan. Everything runs on a temp sqlite database and a temp music folder; the
online cover provider is faked.
"""

from tests.helpers.audio import jpeg_bytes, write_mp3_with_id3


def test_first_scan_indexes_existing_files_without_restart(env):
    """
    A scan performed right after the first startup (via the periodic worker)
    must index the files that were already there. Tag parsing is mocked the
    way the reference user reports it: the real Tinytag parse must also work.
    """
    from swingmusic.library.scanner import scan_library

    folder = env.music / "Artist" / "Album"
    write_mp3_with_id3(folder / "one.mp3", "One", "Artist", album="Album")
    write_mp3_with_id3(folder / "two.mp3", "Two", "Artist", album="Album")

    result = scan_library()
    assert result.added == 2
    assert result.failed == 0

    from sqlalchemy import select

    from swingmusic.db.engine import DbEngine
    from swingmusic.db.libdata import TrackTable

    with DbEngine.manager() as conn:
        rows = conn.execute(select(TrackTable.artists, TrackTable.title)).all()
    assert sorted(row.title for row in rows) == ["One", "Two"]
    assert all("Artist" in row.artists for row in rows)


def test_covers_resolved_after_scan_for_albums_without_tag_art(env):
    """
    Albums whose files carry no embedded art (SoundCloud / Yandex downloads)
    get a cover from the cover provider right after a scan, cached in the
    config dir (never in the music folder, which can be read-only).
    """
    from swingmusic.library import album_files, covers

    calls = []

    def provider(artist, title, album):
        calls.append((artist, album))
        return jpeg_bytes(size=(300, 300))

    covers.set_online_provider(provider)
    covers.set_default_cache(None)
    try:
        folder = env.music / "Unknown Artist"
        write_mp3_with_id3(folder / "song.mp3", "Song", "Unknown Artist", album="Singles")

        from swingmusic.library.scanner import scan_library

        assert scan_library().added == 1
        assert album_files.resolve_covers_from_db() == 1
        assert calls == [("Unknown Artist", "Singles")]

        cache = covers.default_cache()
        assert str(cache.root).startswith(str(env.config_parent))
        assert not any(env.music.rglob("*.webp"))
        card = next(cache.cards_dir().glob("*.webp"))
        assert card.stat().st_size > 0

        # an already cached album is not resolved again
        assert album_files.resolve_covers_from_db() == 0
        assert len(calls) == 1
    finally:
        covers.reset_online_provider()
        covers.set_default_cache(None)
