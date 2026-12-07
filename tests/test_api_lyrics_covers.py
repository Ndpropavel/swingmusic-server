"""
HTTP level: GET /api/lyrics/<track_id> and GET /api/covers/<key>.
The Yandex provider is faked; files are real (ID3 + images written to disk).
"""

from urllib.parse import quote

import pytest

from pathlib import Path

from tests.helpers.audio import jpeg_bytes, write_mp3_with_id3


def login(test_client):
    resp = test_client.post(
        "/auth/profile/create", json={"username": "tester", "password": "secret-pass"}
    )
    assert resp.status_code == 200


@pytest.fixture()
def indexed(env):
    # the auth hook list is only added by build(); re-registering it once per
    # rebuild needs a fresh app, but this test file only needs one
    from swingmusic.library import covers, lyrics as lyrics_service
    from swingmusic.library.scanner import scan_library

    covers.set_online_provider(lambda *a: None)
    # trackhashes follow the path and pytest reuses ``tmp_path`` names across
    # runs: a cached lyric from an earlier run must not leak into this one
    from swingmusic.db.engine import DbEngine
    from swingmusic.db.lyricscache import LyricsCacheTable

    with DbEngine.manager(commit=True) as conn:
        conn.execute(LyricsCacheTable.__table__.delete())

    folder = env.music / "Artist" / "Album"
    write_mp3_with_id3(folder / "one.mp3", "One", "Artist", album="Album")
    write_mp3_with_id3(folder / "two.mp3", "Two", "Artist", album="Album")
    scan_library()

    from swingmusic.library import scanner

    scanner.refresh_memory_stores()

    yield folder
    lyrics_service.set_provider_factory(None)
    # leave no tracks behind in the shared in-memory store
    from swingmusic.store.albums import AlbumStore
    from swingmusic.store.artists import ArtistStore
    from swingmusic.store.tracks import TrackStore

    TrackStore.trackhashmap = {}
    AlbumStore.albummap = {}
    ArtistStore.artistmap = {}


def track_of(title):
    from swingmusic.store.tracks import TrackStore

    return next(t for t in TrackStore.get_flat_list() if t.title == title)


class FakeYandex:
    def __init__(self, lyrics="Line A\nLine B"):
        self.lyrics = lyrics

    def search_tracks(self, text, limit=10):
        for title in ("One", "Two"):
            if title in text:
                return [{"id": "9", "title": title, "artist": "Artist", "duration": 1}]
        return []

    def supplement_lyrics(self, tid):
        return self.lyrics


@pytest.fixture()
def indexed_client(app):
    c = app.test_client()
    login(c)
    return c


def test_lyrics_route_is_registered(indexed_client):
    """
    Regression: the blueprint used to be written but never registered, so every
    ``GET /api/lyrics/<id>`` (and the legacy POST) answered 404.
    """
    rules = {r.rule for r in indexed_client.application.url_map.iter_rules()}
    assert "/api/lyrics/<path:track_id>" in rules
    assert "/api/lyrics" in rules


def test_lyrics_sidecar(indexed, indexed_client):
    path = indexed / "one.mp3"
    path.with_suffix(".lrc").write_text("[00:10.00]hello\n[00:20.00]world\n")

    resp = indexed_client.get(f"/api/lyrics/{track_of('One').trackhash}")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "ok"
    assert data["format"] == "lrc"
    assert data["synced"] is True
    assert data["lines"][0] == {"index": 0, "time": 10000, "text": "hello"}


def test_lyrics_from_yandex_is_cached(indexed, indexed_client):
    from swingmusic.library import lyrics as lyrics_service

    fake = FakeYandex()
    lyrics_service.set_provider_factory(lambda: fake)

    track = track_of("Two")
    data = indexed_client.get(f"/api/lyrics/{track.trackhash}").get_json()
    assert data["status"] == "ok"
    assert data["source"] == "yandex"
    assert [line["text"] for line in data["lines"]] == ["Line A", "Line B"]
    assert (indexed / "two.lrc").is_file()

    # served from the file afterwards
    again = indexed_client.get(f"/api/lyrics/{track.trackhash}").get_json()
    assert again["source"] == "file"


def test_lyrics_on_read_only_library_come_from_the_database(indexed, indexed_client):
    """
    ``0555`` library: no ``.lrc`` may be written into it (even as root); the
    fetched lyrics are stored in ``lyrics_cache`` and served from there.
    """
    import os

    from swingmusic.library import lyrics as lyrics_service
    from swingmusic.db.lyricscache import LyricsCacheTable

    lyrics_service.set_provider_factory(lambda: FakeYandex(lyrics="Ro Line 1\nRo Line 2"))
    lyrics_service.get_cache().clear()
    track = track_of("Two")
    folder = indexed
    os.chmod(folder, 0o555)
    try:
        data = indexed_client.get(f"/api/lyrics/{track.trackhash}").get_json()
        assert data["status"] == "ok"
        assert data["source"] == "yandex"
        assert not (folder / "two.lrc").exists()
        assert LyricsCacheTable.get(track.trackhash) == "Ro Line 1\nRo Line 2"

        again = indexed_client.get(f"/api/lyrics/{track.trackhash}").get_json()
        assert again["source"] == "cache"
        assert [line["text"] for line in again["lines"]] == ["Ro Line 1", "Ro Line 2"]
    finally:
        os.chmod(folder, 0o755)


def test_lyrics_not_found_is_200(indexed, indexed_client):
    from swingmusic.library import lyrics as lyrics_service

    lyrics_service.set_provider_factory(lambda: None)
    data = indexed_client.get(f"/api/lyrics/{track_of('One').trackhash}").get_json()
    assert data["status"] == "not_found"
    assert data["lines"] == []


def test_lyrics_unknown_track_is_not_found(indexed_client):
    resp = indexed_client.get("/api/lyrics/does-not-exist")
    assert resp.status_code == 200
    assert resp.get_json()["status"] == "not_found"


def test_lyrics_by_filepath(indexed, indexed_client):
    (indexed / "one.lrc").write_text("plain text\n")
    # the web client's id for a file: <pathhash>/<filename>. The pathhash of
    # a track is built from its folder (with a trailing slash, see Track).
    from swingmusic.library.scanner import filepath_hash

    pathhash = filepath_hash(str(indexed) + "/")
    resp = indexed_client.get(f"/api/lyrics/{pathhash}/one.mp3")
    assert resp.status_code == 200, resp.get_data()[:300]
    data = resp.get_json()
    assert data["status"] == "ok"
    assert data["source"] == "file"


def test_lyrics_by_client_image_id(indexed, indexed_client):
    """
    The web client addresses a track with the first segment of its ``image``
    (``<pathhash>.webp?pathhash=<pathhash>``) followed by the file name.
    """
    (indexed / "one.lrc").write_text("[00:01.00]client id\n")

    track = track_of("One")
    image = track.image
    # the client URL-encodes every segment (the ``?`` is part of the segment)
    resp = indexed_client.get(f"/api/lyrics/{quote(image, safe='')}/one.mp3")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["status"] == "ok"
    assert data["lines"][0]["text"] == "client id"


def test_lyrics_by_numeric_track_id(indexed, indexed_client):
    (indexed / "one.lrc").write_text("by numeric id\n")
    track_id = track_of("One").id
    data = indexed_client.get(f"/api/lyrics/{track_id}").get_json()
    assert data["status"] == "ok"
    assert data["lines"][0]["text"] == "by numeric id"


def test_legacy_post_lyrics_still_works(indexed, indexed_client):
    (indexed / "one.lrc").write_text("[00:01.00]x\n")
    # create the lrc after indexing: rewrite its mtime so caches do not matter
    track = track_of("One")
    resp = indexed_client.post(
        "/api/lyrics", json={"trackhash": track.trackhash, "filepath": track.filepath}
    )
    assert resp.status_code == 200
    assert resp.get_json()["synced"] is True


def test_cover_endpoint_uses_tag_art(indexed, indexed_client):
    album = track_of("One").albumhash
    # give the album an embedded cover by rewriting one file, then rescan
    write_mp3_with_id3(
        indexed / "one.mp3", "One", "Artist", album="Album", cover=jpeg_bytes((10, 200, 10))
    )
    from swingmusic.library import covers as covers_mod
    from swingmusic.library.album_files import album_files_for

    covers_mod.default_cache().remove(album)
    key = covers_mod.resolve_album_cover(album, album_files_for(album))
    assert key

    resp = indexed_client.get(f"/api/covers/{album}?size=medium")
    assert resp.status_code == 200
    assert resp.mimetype == "image/webp"
    assert "X-Cover-Fallback" not in resp.headers

    thumb = indexed_client.get(f"/api/covers/{album}/thumb?size=small")
    assert thumb.mimetype == "image/webp"


def test_cover_by_trackhash(indexed, indexed_client):
    track = track_of("Two")
    resp = indexed_client.get(f"/api/covers/{track.trackhash}")
    assert resp.status_code == 200
    assert resp.mimetype == "image/webp"


def test_cover_placeholder_when_nothing(indexed, indexed_client):
    resp = indexed_client.get("/api/covers/unknownalbum")
    assert resp.status_code == 200
    assert resp.headers.get("X-Cover-Fallback") == "1"
    assert resp.mimetype == "image/webp"


def test_img_thumbnail_serves_embedded_tag_cover(indexed, indexed_client):
    """
    The web client's tile URL is ``/img/thumbnail/small/<image>``. A track with
    embedded art must get that art, not the default icon (the fallback used to
    be a 200 response, so the managed cover was never reached).
    """
    write_mp3_with_id3(
        indexed / "one.mp3", "One", "Artist", album="Album", cover=jpeg_bytes((10, 200, 10))
    )
    from swingmusic.library import covers as covers_mod

    covers_mod.default_cache().remove(track_of("One").albumhash)

    image = track_of("One").image
    resp = indexed_client.get(f"/img/thumbnail/small/{image}")
    assert resp.status_code == 200
    assert "filename=default.webp" not in resp.headers.get("Content-Disposition", "")
    assert resp.mimetype == "image/webp"
    assert resp.data[:4] in (b"RIFF", b"\xff\xd8\xff\xe0")  # webp or jpeg: real art, not the icon


def test_img_thumbnail_uses_folder_cover(indexed, indexed_client):
    """No tag art: ``cover.jpg`` next to the file is served as the tile."""
    import os

    (indexed / "cover.jpg").write_bytes(jpeg_bytes((200, 10, 10), size=(300, 300)))
    # folder art is picked up on the next scan (mtime of the folder changes)
    os.utime(indexed, None)
    from swingmusic.library import covers as covers_mod
    from swingmusic.library.album_files import album_files_for
    from swingmusic.library.scanner import refresh_memory_stores

    covers_mod.default_cache().remove(track_of("Two").albumhash)
    album = track_of("Two").albumhash
    covers_mod.default_cache().remove(album)
    refresh_memory_stores()

    resp = indexed_client.get(f"/img/thumbnail/small/{track_of('Two').image}")
    assert resp.status_code == 200
    assert "filename=default.webp" not in resp.headers.get("Content-Disposition", "")
    assert resp.data[:4] in (b"RIFF", b"\xff\xd8\xff\xe0")  # webp or jpeg: real art, not the icon
    assert album_files_for(album)


def test_img_thumbnail_never_serves_a_folder_image_under_webp_name(indexed, indexed_client):
    """
    Regression: a ``cover.jpg`` in the pre-render directory used to be served
    as ``<albumhash>.webp`` (an image/jpeg labelled webp, and uncached), which
    also short-circuited the managed cover path.
    """
    from swingmusic.library import covers as covers_mod
    from swingmusic.settings import Paths

    album = track_of("Two").albumhash
    covers_mod.default_cache().remove(album)
    pre = Paths().sm_thumb_path
    pre.mkdir(parents=True, exist_ok=True)
    (pre / f"{album}.webp").write_bytes(jpeg_bytes((1, 2, 3)))

    try:
        resp = indexed_client.get(f"/img/thumbnail/small/{track_of('Two').image}")
        assert resp.status_code == 200
        # served by the managed cover path (a webp), never the plain image
        assert resp.mimetype == "image/webp"
        assert resp.data[:2] == b"RI"
    finally:
        (pre / f"{album}.webp").unlink()
