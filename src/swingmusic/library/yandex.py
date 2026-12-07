"""
Minimal client for the Yandex Music API.

Only the endpoints that were verified against a live account are used
(see YANDEX_INTEGRATION.md):

* ``GET /tracks/<id>``                -> track details (cover, lyricsInfo)
* ``GET /albums/<id>/with-tracks``    -> album with its tracks
* ``GET /users/<login>/playlists/<kind>`` -> user playlist
* ``GET /search?text=..&type=track``  -> track search
* ``GET /tracks/<id>/supplement``     -> plain lyrics (``lyrics.fullLyrics``)
* ``GET /tracks/<id>/download-info``  -> download links (320 kbps file url)

The sync lyrics endpoint (``/lyrics?format=LRC``) is known to return 403 and is
not used.

The token is read from ``YM_TOKEN`` at call time (never hardcoded). All network
IO goes through :class:`YandexClient` so tests can inject a fake.
"""

from __future__ import annotations

import logging
import os
import re
import urllib.parse
from typing import Any, Protocol

import requests

log = logging.getLogger(__name__)

YM_API = "https://api.music.yandex.net"
YM_CLIENT_HEADER = "YandexMusicAndroid/26111171"
DEFAULT_TIMEOUT = 20

COVER_SIZE = "400x400"


class YandexError(RuntimeError):
    """Raised when the Yandex API is unavailable or answers with an error."""


class YandexAuthError(YandexError):
    """Raised when no token is configured."""


def get_token() -> str:
    return (os.environ.get("YM_TOKEN") or "").strip()


def is_configured() -> bool:
    return bool(get_token())


def cover_url(cover_uri: str | None, size: str = COVER_SIZE) -> str:
    """
    Turns a Yandex ``coverUri`` (``avatars.yandex.net/.../%%``) into a
    downloadable https url of the requested size. Returns "" for empty input.
    """
    if not cover_uri:
        return ""
    uri = cover_uri.replace("%%", size)
    if uri.startswith("http://") or uri.startswith("https://"):
        return uri
    return "https://" + uri


def _artists(track: dict) -> str:
    names = [a.get("name") for a in track.get("artists") or [] if a.get("name")]
    return ", ".join(names)


def normalize_track(track: dict) -> dict:
    """
    Flattens a Yandex track object into the dict used by the lyrics provider,
    the dropbox and the cover provider.
    """
    albums = track.get("albums") or [{}]
    album = albums[0] if albums else {}
    album_id = album.get("id") or track.get("albums") or ""
    if isinstance(album_id, list):
        album_id = album_id[0] if album_id else ""
    cover = track.get("coverUri") or album.get("coverUri") or ""

    return {
        "id": str(track.get("id") or ""),
        "title": track.get("title") or "",
        "artist": _artists(track),
        "album": album.get("title") or "",
        "album_id": str(album_id or ""),
        "duration": int((track.get("durationMs") or 0) / 1000),
        "cover": cover_url(cover),
        "url": (
            f"https://music.yandex.ru/album/{album_id}/track/{track.get('id')}"
            if album_id and track.get("id")
            else ""
        ),
    }


class _Http(Protocol):
    def get(self, url: str, **kwargs) -> Any: ...


class YandexClient:
    """
    Thin wrapper around the Yandex Music REST API.
    """

    def __init__(self, token: str | None = None, session: _Http | None = None):
        self._token = token
        self.session = session or requests.Session()

    @property
    def token(self) -> str:
        return (self._token if self._token is not None else get_token()).strip()

    def headers(self) -> dict[str, str]:
        return {
            "Authorization": f"OAuth {self.token}",
            "X-Yandex-Music-Client": YM_CLIENT_HEADER,
        }

    def get_json(self, path: str, params: dict | None = None) -> Any:
        if not self.token:
            raise YandexAuthError("YM_TOKEN is not set")
        url = YM_API + path
        resp = self.session.get(url, headers=self.headers(), params=params, timeout=DEFAULT_TIMEOUT)
        status = getattr(resp, "status_code", 200)
        ok = getattr(resp, "ok", True)
        if not ok or status >= 400:
            if status in (401, 403):
                raise YandexAuthError(f"Yandex API returned {status} for {path}")
            raise YandexError(f"Yandex API returned {status} for {path}")
        return resp.json()

    # -- reader endpoints -------------------------------------------------
    def track(self, track_id: str) -> dict:
        data = self.get_json(f"/tracks/{track_id}")
        result = data.get("result") or []
        if not result:
            raise YandexError(f"track {track_id} not found")
        return result[0]

    def album_tracks(self, album_id: str) -> list[dict]:
        data = self.get_json(f"/albums/{album_id}/with-tracks")
        result = data.get("result") or {}
        tracks = []
        for volume in result.get("volumes") or []:
            tracks.extend(volume)
        return tracks

    def playlist_tracks(self, owner: str, kind: str) -> list[dict]:
        owner = urllib.parse.quote(owner, safe="")
        data = self.get_json(f"/users/{owner}/playlists/{kind}")
        result = data.get("result") or {}
        if isinstance(result, list):
            result = result[0] if result else {}
        tracks = []
        for item in result.get("tracks") or []:
            # a playlist entry is {"track": {...}, "recent": ...} for tracks
            # that are still in the catalogue and a bare track dict otherwise
            if isinstance(item, dict) and isinstance(item.get("track"), dict):
                tracks.append(item["track"])
            elif isinstance(item, dict) and item.get("id"):
                tracks.append(item)
        return tracks

    def search_tracks(self, text: str, limit: int = 10) -> list[dict]:
        data = self.get_json("/search", params={"text": text, "type": "track", "page": 0})
        result = ((data.get("result") or {}).get("tracks") or {}).get("results") or []
        return result[:limit]

    def supplement_lyrics(self, track_id: str) -> str:
        data = self.get_json(f"/tracks/{track_id}/supplement")
        lyrics = ((data.get("result") or {}).get("lyrics")) or {}
        return lyrics.get("fullLyrics") or ""

    def download_info(self, track_id: str) -> list[dict]:
        data = self.get_json(f"/tracks/{track_id}/download-info")
        return data.get("result") or []


# ---------------------------------------------------------------------------
# URL parsing
# ---------------------------------------------------------------------------

YANDEX_HOSTS = ("music.yandex.", "yandex.ru/music", "yandex.com/music")
YANDEX_TRACK_RE = re.compile(r"/tracks?/(\d+)")
YANDEX_ALBUM_RE = re.compile(r"/albums?/(\d+)")
YANDEX_PLAYLIST_RE = re.compile(r"/users/([^/?#]+)/playlists/(\d+)")


def is_yandex_url(url: str) -> bool:
    return any(host in url for host in YANDEX_HOSTS)


def parse_yandex_url(url: str) -> tuple[str, str, str]:
    """
    Returns (kind, id, owner) where kind is "track", "album" or "playlist".
    Raises YandexError for anything else.
    """
    if match := YANDEX_PLAYLIST_RE.search(url):
        return "playlist", match.group(2), match.group(1)
    if match := YANDEX_TRACK_RE.search(url):
        return "track", match.group(1), ""
    if match := YANDEX_ALBUM_RE.search(url):
        return "album", match.group(1), ""
    raise YandexError("unsupported Yandex link (expected track, album or playlist)")


def download_file_url(download_info_url: str, session: _Http | None = None) -> str:
    """
    ``downloadInfoUrl`` hosts an XML document; the real file url is
    ``https://<host>/get-mp3/<s>/<ts><path>`` (verified, see YANDEX_INTEGRATION.md).
    """
    session = session or requests.Session()
    resp = session.get(
        download_info_url, headers={"User-Agent": "Mozilla/5.0"}, timeout=DEFAULT_TIMEOUT
    )
    text = resp.text

    def field(name: str) -> str:
        match = re.search(rf"<{name}>(.*?)</{name}>", text)
        if not match:
            raise YandexError(f"download-info is missing <{name}>")
        return match.group(1)

    return f"https://{field('host')}/get-mp3/{field('s')}/{field('ts')}{field('path')}"


def client_or_none() -> YandexClient | None:
    """Returns a client when a token is configured, else None."""
    if not is_configured():
        return None
    return YandexClient()


__all__ = [
    "YandexClient",
    "YandexError",
    "YandexAuthError",
    "cover_url",
    "normalize_track",
    "parse_yandex_url",
    "download_file_url",
    "is_yandex_url",
    "client_or_none",
    "get_token",
    "is_configured",
]
