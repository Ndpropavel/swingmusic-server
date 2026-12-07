"""
``/img/thumbnail`` online-cover behaviour.

Regressions covered:

* an album with no local art used to serve the generic fallback image (200)
  on the first request and keep serving it, so the provider-loaded cover was
  never shown (the lookup ran in the background, after the response);
* every request for a cover-less album re-ran the provider in the background
  (a network lookup per tile);
* a cache thumb removed between lookup and send must fall back, not 500;
* embedded tag art always wins over the provider.

Every test gets its own music file and album (``album``/``title`` parameter),
so no test can be throttled or served by another test's album-hash entry.
The provider is a fake everywhere: no network in tests.
"""

import os
import time
from io import BytesIO
from pathlib import Path

import pytest
from PIL import Image


from tests.helpers.audio import jpeg_bytes, png_bytes, write_mp3_with_id3

from swingmusic.library.scanner import refresh_memory_stores, scan_library

# pytest collects conftest plugins from this module name (see conftest.py)
pytest_plugins = ["tests.test_api_lyrics_covers"]


@pytest.fixture()
def album(env, indexed):
    """A one-track album just for this test; returns (path, track)."""

    def make(album_name: str, color=None):
        folder = env.music / "Isolated" / album_name
        write_mp3_with_id3(
            folder / "track.mp3", album_name, "Isolated", album=album_name, cover=color
        )
        scan_library()
        refresh_memory_stores()
        track = next(t for t in _tracks() if t.album == album_name)
        return folder, track

    return make


def _tracks():
    from swingmusic.store.tracks import TrackStore

    return TrackStore.get_flat_list()


@pytest.fixture(autouse=True)
def _clean_lookups():
    """The provider retry window is module state shared by all tests."""
    from swingmusic.api import imgserver

    with imgserver._cover_lookups_lock:
        imgserver._cover_lookups.clear()
    yield
    with imgserver._cover_lookups_lock:
        imgserver._cover_lookups.clear()


def _thumb(client, track):
    return client.get(f"/img/thumbnail/small/{track.image}")


def _is_real_cover(resp) -> bool:
    """The route answered with the fallback icon instead of a resolved cover."""
    if "default.webp" in resp.headers.get("Content-Disposition", ""):
        return False
    return resp.data[:4] == b"RIFF"


def _mean_rgb(resp):
    return Image.open(BytesIO(resp.data)).convert("RGB").resize((1, 1)).getpixel((0, 0))


def _wait_for(condition, timeout=5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if condition():
            return True
        time.sleep(0.02)
    return condition()


def _provider(color, calls):
    def provider(artist, title, album):
        calls.append((artist, title, album))
        return png_bytes(color, size=(300, 300))

    return provider


def test_provider_cover_is_served_after_the_first_request(album, indexed_client):
    from swingmusic.library import covers

    _, track = album("With Provider Cover")
    calls = []
    covers.set_online_provider(_provider((30, 200, 30), calls))

    first = _thumb(indexed_client, track)
    assert first.status_code == 200
    # first view has no cover yet; the provider runs once (background thread)
    assert not _is_real_cover(first)
    assert _wait_for(lambda: len(calls) == 1)
    assert _wait_for(lambda: covers.default_cache().thumb_path(track.albumhash, "small"))

    # the next view serves the provider's cover straight from the cache
    again = _thumb(indexed_client, track)
    assert _is_real_cover(again)
    r, g, b = _mean_rgb(again)
    assert g > 180 and r < 80
    assert len(calls) == 1  # cached, no second lookup


def test_provider_is_not_asked_again_within_the_retry_window(album, indexed_client):
    from swingmusic.api import imgserver
    from swingmusic.library import covers

    _, track = album("Coverless Album")
    calls = []

    def provider(artist, title, album):
        calls.append(artist)
        return None

    covers.set_online_provider(provider)

    for _ in range(3):
        resp = _thumb(indexed_client, track)
        assert resp.status_code == 200
        assert not _is_real_cover(resp)
    assert len(calls) == 1

    # after the retry window the provider is tried again (next request)
    with imgserver._cover_lookups_lock:
        imgserver._cover_lookups[track.albumhash] = (
            time.time() - imgserver.COVER_LOOKUP_RETRY_SECONDS - 1
        )
    resp = _thumb(indexed_client, track)
    assert not _is_real_cover(resp)
    # the background lookup is racing this request: wait for it
    assert _wait_for(lambda: len(calls) == 2)


def test_written_tag_cover_wins_over_the_provider(album, indexed_client):
    from swingmusic.library import covers

    _, track = album("Tagged Album", color=png_bytes((10, 10, 220)))
    calls = []
    covers.set_online_provider(_provider((250, 0, 0), calls))

    resp = _thumb(indexed_client, track)
    assert resp.status_code == 200
    assert _is_real_cover(resp)
    r, g, b = _mean_rgb(resp)
    assert b > 150 and r < 80  # the blue tag art, not the provider's red
    assert calls == []


def test_missing_thumb_file_falls_back_instead_of_500(album, indexed_client, monkeypatch):
    """The cache thumb was deleted between lookup and send: answer the fallback."""
    from swingmusic.api import imgserver
    from swingmusic.library import covers

    _, track = album("Vanishing Thumb")
    calls = []
    covers.set_online_provider(_provider((30, 200, 30), calls))
    assert not _is_real_cover(_thumb(indexed_client, track))
    assert _wait_for(lambda: covers.default_cache().thumb_path(track.albumhash, "small"))
    assert _is_real_cover(_thumb(indexed_client, track))

    def gone(*args, **kwargs):
        raise FileNotFoundError("gone")

    monkeypatch.setattr(imgserver, "send_file", gone)
    resp = _thumb(indexed_client, track)
    assert resp.status_code == 200
    assert resp.mimetype == "image/webp"


def test_folder_cover_is_used_before_the_provider(album, indexed_client):
    from swingmusic.library import covers

    folder, track = album("Folder Cover Album")
    (Path(folder) / "cover.jpg").write_bytes(jpeg_bytes((200, 10, 200), size=(300, 300)))
    os.utime(folder, None)
    scan_library()
    refresh_memory_stores()
    calls = []
    covers.set_online_provider(_provider((30, 200, 30), calls))

    resp = _thumb(indexed_client, track)
    assert _is_real_cover(resp)
    assert calls == []
    time.sleep(0.1)  # a background lookup would have fired by now
    assert calls == []


def test_folder_cover_is_resolved_on_the_request(album, indexed_client):
    """Local art (folder image) is resolved synchronously: first view has it."""
    folder, track = album("Local Folder Album")
    (Path(folder) / "folder.png").write_bytes(png_bytes((0, 120, 240), size=(300, 300)))
    os.utime(folder, None)
    scan_library()
    refresh_memory_stores()
    from swingmusic.library import covers

    covers.set_online_provider(lambda *a: None)
    resp = _thumb(indexed_client, track)
    assert _is_real_cover(resp)
    r, g, b = _mean_rgb(resp)
    assert b > 180 and r < 60
