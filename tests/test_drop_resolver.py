"""
Link resolution for the dropbox: Yandex URLs go through the API, SoundCloud /
YouTube through an injected yt-dlp JSON producer. No network.
"""

import pytest

from swingmusic.library.drop.resolver import (
    ResolveError,
    Resolver,
    is_soundcloud,
    is_youtube,
    resolve_yandex,
)


class FakeYandex:
    def __init__(self):
        self.calls = []

    def track(self, tid):
        self.calls.append(("track", tid))
        return {
            "id": tid,
            "title": "Single",
            "artists": [{"name": "A"}],
            "durationMs": 1000,
            "albums": [{"id": 1, "title": "Alb"}],
        }

    def album_tracks(self, aid):
        self.calls.append(("album", aid))
        return [
            {"id": 1, "title": "one", "artists": [{"name": "A"}]},
            {"id": 2, "title": "two", "artists": [{"name": "B"}]},
        ]

    def playlist_tracks(self, owner, kind):
        self.calls.append(("playlist", owner, kind))
        return [{"id": 3, "title": "pl", "artists": [{"name": "C"}]}]


def test_yandex_track_link():
    result = resolve_yandex("https://music.yandex.ru/album/9/track/77", FakeYandex())
    assert [t.title for t in result.tracks] == ["Single"]
    assert result.tracks[0].source == "yandex"
    assert result.tracks[0].source_id == "77"


def test_yandex_album_link():
    api = FakeYandex()
    result = resolve_yandex("https://music.yandex.ru/album/9", api)
    assert [t.title for t in result.tracks] == ["one", "two"]
    assert api.calls == [("album", "9")]


def test_yandex_playlist_link():
    result = resolve_yandex("https://music.yandex.ru/users/me/playlists/3", FakeYandex())
    assert [t.artist for t in result.tracks] == ["C"]


def test_unsupported_yandex_link():
    from swingmusic.library.yandex import YandexError

    with pytest.raises(YandexError):
        resolve_yandex("https://music.yandex.ru/artist/5", FakeYandex())


def test_yandex_requires_token():
    resolver = Resolver(yandex=None)
    with pytest.raises(ResolveError, match="YM_TOKEN"):
        resolver.resolve("https://music.yandex.ru/album/1")


def test_soundcloud_set():
    data = {
        "title": "My set",
        "entries": [
            {
                "id": 1,
                "title": "a",
                "uploader": "U1",
                "duration": 100,
                "webpage_url": "https://sc/1",
            },
            {"id": 2, "title": "b", "uploader": "U2", "thumbnail": "http://t"},
            None,
        ],
    }
    resolver = Resolver(ytdlp_json=lambda url: data)
    result = resolver.resolve("https://soundcloud.com/u/sets/my-set")

    assert result.title == "My set"
    assert [t.title for t in result.tracks] == ["a", "b"]
    assert result.tracks[0].source == "soundcloud"
    assert result.tracks[0].album == "My set"
    assert result.tracks[1].artist == "U2"


def test_soundcloud_single_track():
    data = {"id": 5, "title": "solo", "uploader": "U"}
    resolver = Resolver(ytdlp_json=lambda url: data)
    result = resolver.resolve("soundcloud.com/u/solo")
    assert [t.title for t in result.tracks] == ["solo"]
    assert result.tracks[0].url == "https://soundcloud.com/u/solo"


def test_empty_playlist_is_an_error():
    resolver = Resolver(ytdlp_json=lambda url: {"entries": []})
    with pytest.raises(ResolveError):
        resolver.resolve("https://soundcloud.com/u/sets/empty")


def test_spotify_and_unknown_rejected():
    resolver = Resolver(ytdlp_json=lambda url: pytest.fail("must not be called"))
    with pytest.raises(ResolveError, match="Spotify"):
        resolver.resolve("https://open.spotify.com/track/1")
    with pytest.raises(ResolveError):
        resolver.resolve("https://example.com/x")


def test_host_helpers():
    assert is_soundcloud("https://on.soundcloud.com/abc")
    assert is_youtube("https://youtu.be/abc")
    assert not is_youtube("https://soundcloud.com/x")
