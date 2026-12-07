"""
The web client loads every tile from ``/img/thumbnail/small/<image>``; a track
with no embedded art gets its cover from the cover provider, resolved after a
scan and cached in the config dir.
"""

from pathlib import Path

from tests.helpers.audio import jpeg_bytes, write_mp3_with_id3


def test_img_thumbnail_resolves_cover_without_embedded_art(env):
    """
    The web client loads every tile from ``/img/thumbnail/small/<image>``; a
    track with no embedded art gets its cover from the cover provider, served
    from the config-dir cache (route behaviour is tested in test_api_covers).
    """
    from swingmusic.library import album_files, covers
    from swingmusic.library.scanner import refresh_memory_stores, scan_library
    from swingmusic.store.tracks import TrackStore

    folder = Path(env.music) / "Unknown Artist" / "Singles"
    write_mp3_with_id3(folder / "song.mp3", "Song", "Unknown Artist", album="Singles")

    calls = []

    def provider(artist, title, album):
        calls.append((artist, title, album))
        return jpeg_bytes(color=(30, 30, 200), size=(300, 300))

    covers.set_default_cache(None)
    try:
        scan_library()
        refresh_memory_stores()
        albumhash = TrackStore.get_flat_list()[0].albumhash

        assert album_files.resolve_covers_from_db(provider=provider) == 1
        assert calls == [("Unknown Artist", "Song", "Singles")]
        thumb = covers.default_cache().thumb_path(albumhash, "small")
        assert thumb is not None and thumb.read_bytes()[:4] == b"RIFF"

        # no art and no provider match: nothing cached, the icon is served
        covers.default_cache().remove(albumhash)
        assert album_files.resolve_covers_from_db(provider=lambda *a: None) == 0
        assert covers.default_cache().thumb_path(albumhash, "small") is None
    finally:
        covers.reset_online_provider()
        covers.set_default_cache(None)
        TrackStore.trackhashmap = {}
        from swingmusic.store.albums import AlbumStore
        from swingmusic.store.artists import ArtistStore

        AlbumStore.albummap = {}
        ArtistStore.artistmap = {}
