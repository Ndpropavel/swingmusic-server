"""
Yandex Music client: only documented endpoints, url shapes, cover urls and
download-info XML parsing (HTTP producer faked with a fake requests session).
"""

import os

import pytest

from swingmusic.library import yandex
from swingmusic.library.yandex import (
    YandexAuthError,
    YandexClient,
    YandexError,
    cover_url,
    download_file_url,
    normalize_track,
    parse_yandex_url,
)


class FakeResp:
    def __init__(self, data=None, text="", status=200):
        self._data = data
        self.text = text
        self.status_code = status
        self.ok = status < 400

    def json(self):
        return self._data


class FakeSession:
    def __init__(self, routes):
        self.routes = routes
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        for frag, resp in self.routes.items():
            if frag in url:
                return resp() if callable(resp) else resp
        return FakeResp({}, status=404)


@pytest.fixture(autouse=True)
def token(monkeypatch):
    monkeypatch.setenv("YM_TOKEN", "test-token")
    yield


def test_missing_token_raises(monkeypatch):
    monkeypatch.delenv("YM_TOKEN")
    with pytest.raises(YandexAuthError):
        YandexClient().get_json("/account/status")


def test_headers():
    client = YandexClient(token="abc")
    assert client.headers()["Authorization"] == "OAuth abc"
    assert client.headers()["X-Yandex-Music-Client"].startswith("YandexMusicAndroid")


def test_track_endpoint_and_normalisation():
    raw = {
        "id": 5,
        "title": "Song",
        "durationMs": 185000,
        "artists": [{"name": "A"}, {"name": "B"}],
        "albums": [{"id": 7, "title": "Album", "coverUri": "avatars.yandex.net/x/%%"}],
        "coverUri": "",
    }
    session = FakeSession({"/tracks/5": FakeResp({"result": [raw]})})
    norm = normalize_track(YandexClient(token="t", session=session).track("5"))

    assert norm["artist"] == "A, B"
    assert norm["duration"] == 185
    assert norm["cover"] == "https://avatars.yandex.net/x/400x400"
    assert norm["url"] == "https://music.yandex.ru/album/7/track/5"


def test_album_with_tracks_flattens_volumes():
    data = {
        "result": {
            "volumes": [
                [{"id": 1, "title": "a"}, {"id": 2, "title": "b"}],
                [{"id": 3, "title": "c"}],
            ]
        }
    }
    session = FakeSession({"/albums/9/with-tracks": FakeResp(data)})
    tracks = YandexClient(token="t", session=session).album_tracks("9")
    assert [t["id"] for t in tracks] == [1, 2, 3]


def test_playlist_tracks_unwrap():
    data = {"result": {"tracks": [{"track": {"id": 1, "title": "a"}}, {"id": 2, "title": "b"}]}}
    session = FakeSession({"/playlists/3": FakeResp(data)})
    tracks = YandexClient(token="t", session=session).playlist_tracks("someone", "3")
    assert [t["id"] for t in tracks] == [1, 2]


def test_supplement_lyrics():
    data = {"result": {"lyrics": {"fullLyrics": "hello"}}}
    session = FakeSession({"/supplement": FakeResp(data)})
    assert YandexClient(token="t", session=session).supplement_lyrics("1") == "hello"


def test_http_errors():
    session = FakeSession({"/tracks/1": FakeResp({}, status=403)})
    with pytest.raises(YandexAuthError):
        YandexClient(token="t", session=session).get_json("/tracks/1")

    session = FakeSession({"/x": FakeResp({}, status=500)})
    with pytest.raises(YandexError):
        YandexClient(token="t", session=session).get_json("/x")


def test_parse_urls():
    assert parse_yandex_url("https://music.yandex.ru/album/123/track/456") == ("track", "456", "")
    assert parse_yandex_url("https://music.yandex.ru/album/123") == ("album", "123", "")
    assert parse_yandex_url("https://music.yandex.ru/users/me/playlists/1000") == (
        "playlist",
        "1000",
        "me",
    )
    assert parse_yandex_url("https://music.yandex.ru/users/me/playlists/1000?utm=1")[1] == "1000"
    with pytest.raises(YandexError):
        parse_yandex_url("https://music.yandex.ru/artist/1")


def test_cover_url():
    assert cover_url("avatars.yandex.net/a/%%", "400x400") == "https://avatars.yandex.net/a/400x400"
    assert cover_url("http://cdn/x/%%") == "http://cdn/x/400x400"
    assert cover_url(None) == ""


def test_download_info_url():
    xml = (
        "<download-info><host>storage.mds.yandex.net</host>"
        "<path>/get-mp3/abc</path><ts>123</ts><s>sign</s></download-info>"
    )
    session = FakeSession({"download": FakeResp(text=xml)})
    url = download_file_url("https://storage.example/download", session)
    assert url == "https://storage.mds.yandex.net/get-mp3/sign/123/get-mp3/abc"


def test_client_or_none(monkeypatch):
    assert yandex.client_or_none() is not None
    monkeypatch.delenv("YM_TOKEN")
    assert yandex.client_or_none() is None
    _ = os
