"""
Cover resolution: tags -> folder image -> online provider, caching in the
config dir and invalidation by source mtime.
"""

import os

import pytest

from swingmusic.library import covers as covers_mod
from swingmusic.library.covers import (
    AlbumFile,
    CoverCache,
    default_cache,
    find_cover_source,
    folder_cover,
    resolve_album_cover,
    set_online_provider,
)
from tests.helpers.audio import jpeg_bytes, png_bytes, write_mp3_with_id3


@pytest.fixture()
def cache(env):
    c = CoverCache(env.paths.covers_path)
    covers_mod.set_default_cache(c)
    yield c
    covers_mod.set_default_cache(None)


def album_file(path, artist="Artist", title="Song", album="Album"):
    stat = os.stat(path)
    return AlbumFile(
        filepath=str(path),
        mtime=stat.st_mtime,
        size=stat.st_size,
        artist=artist,
        title=title,
        album=album,
    )


def test_embedded_artwork_is_used_first(env, cache, tmp_path):
    called = []
    set_online_provider(lambda *a: called.append(a) or png_bytes())

    song = write_mp3_with_id3(
        env.music / "cover.jpg", "Song", "Artist", album="A", cover=jpeg_bytes()
    )
    source = find_cover_source([album_file(song)])
    assert source.kind == "tag"
    assert called == []


def test_folder_image_used_when_no_embedded_art(env, cache):
    folder = env.music / "Artist" / "Album"
    folder.mkdir(parents=True)
    song = write_mp3_with_id3(folder / "song.mp3", "Song", "Artist")
    (folder / "cover.jpg").write_bytes(jpeg_bytes())

    source = find_cover_source([album_file(song)])
    assert source.kind == "folder"
    assert source.origin.endswith("cover.jpg")


def test_folder_jpg_spellings(env):
    folder = env.music / "x"
    folder.mkdir()
    (folder / "folder.PNG").write_bytes(png_bytes())
    assert folder_cover(folder).name == "folder.PNG"


def test_online_provider_is_the_last_resort(env, cache):
    song = write_mp3_with_id3(env.music / "s.mp3", "Song", "Artist", album="Online album")
    set_online_provider(lambda artist, title, album: png_bytes(color=(0, 120, 0)))

    source = find_cover_source([album_file(song, album="Online album")])
    assert source.kind == "online"
    assert source.data


def test_online_provider_failure_is_swallowed(env, cache):
    song = write_mp3_with_id3(env.music / "s.mp3", "Song", "Artist")

    def broken(*a):
        raise RuntimeError("network down")

    set_online_provider(broken)
    source = find_cover_source([album_file(song)])
    assert source.kind == "none"


def test_no_provider_and_no_artwork_means_no_cover(env, cache, monkeypatch):
    monkeypatch.delenv("YM_TOKEN", raising=False)
    song = write_mp3_with_id3(env.music / "s.mp3", "Song", "Artist")
    assert resolve_album_cover("album1", [album_file(song)]) == ""
    assert cache.thumb_path("album1") is None


def test_cache_lives_in_config_dir_and_never_in_library(env, cache):
    song = write_mp3_with_id3(env.music / "s.mp3", "Song", "Artist", cover=jpeg_bytes())
    key = resolve_album_cover("albumX", [album_file(song)])

    assert key
    assert cache.thumb_path("albumX", "large").is_relative_to(env.paths.covers_path)
    assert cache.card_path("albumX", "medium") is not None
    # nothing was created next to the song
    assert sorted(p.name for p in env.music.iterdir()) == ["s.mp3"]
    # all sizes exist and are valid webp
    from PIL import Image

    for size in ("xsmall", "small", "medium", "large", "original"):
        with Image.open(cache.thumb_path("albumX", size)) as img:
            assert img.format == "WEBP"


def test_second_call_does_not_rescan(env, cache, monkeypatch):
    song = write_mp3_with_id3(env.music / "s.mp3", "Song", "Artist", cover=jpeg_bytes())
    resolve_album_cover("albumY", [album_file(song)])

    def boom(*a):
        raise AssertionError("cached cover must not be re-read")

    monkeypatch.setattr(covers_mod, "read_tag_cover", boom)
    assert resolve_album_cover("albumY", [album_file(song)])


def test_invalidation_when_source_file_changes(env, cache):
    song = write_mp3_with_id3(env.music / "s.mp3", "Song", "Artist", cover=jpeg_bytes((1, 1, 1)))
    key1 = resolve_album_cover("albumZ", [album_file(song)])
    assert cache.read_meta("albumZ") is not None

    # replace the embedded art and bump the mtime
    write_mp3_with_id3(song, "Song", "Artist", cover=jpeg_bytes((250, 0, 0)))
    future = os.path.getmtime(song) + 100
    os.utime(song, (future, future))

    key2 = resolve_album_cover("albumZ", [album_file(song)])
    assert key1 and key2
    assert key1 != key2
    assert cache.read_meta("albumZ")["source_key"] == key2


def test_corrupt_image_is_ignored(env, cache):
    bad = AlbumFile(filepath="", mtime=0, size=0)
    assert cache.store("bad", b"not an image", source_key="k") is False
    assert cache.thumb_path("bad") is None
    _ = bad


def test_small_image_is_not_upscaled(env, cache):
    from PIL import Image

    song = write_mp3_with_id3(env.music / "s.mp3", "Song", "Artist", cover=png_bytes(size=(40, 40)))
    resolve_album_cover("tiny", [album_file(song)])
    with Image.open(cache.thumb_path("tiny", "large")) as img:
        assert img.size == (40, 40)


def test_default_cache_is_singleton():
    assert default_cache() is default_cache()
