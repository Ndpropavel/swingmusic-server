"""
Resolve a pasted link into a list of tracks to download.

Supported:

* ``music.yandex.ru/album/<id>[/track/<id>]`` and ``/track/<id>`` -- Yandex API;
* ``music.yandex.ru/users/<login>/playlists/<kind>`` -- Yandex API;
* ``soundcloud.com/...`` (track or set) -- ``yt-dlp -J``;
* ``youtube.com`` / ``youtu.be`` -- ``yt-dlp -J`` (bonus, same code path).

A track record (``DropTrack``) carries everything the fetcher needs; the
network implementation is injectable so the tests run offline.
"""

from __future__ import annotations

import json
import logging
import re
import subprocess
from dataclasses import dataclass, field
from typing import Callable, Protocol

log = logging.getLogger(__name__)


class ResolveError(RuntimeError):
    """The link cannot be resolved (unsupported, private, empty)."""


@dataclass
class DropTrack:
    artist: str
    title: str
    album: str = ""
    duration: int = 0
    source: str = ""  # "yandex" | "soundcloud" | "youtube"
    source_id: str = ""
    url: str = ""
    cover: str = ""

    def as_dict(self) -> dict:
        return {
            "artist": self.artist,
            "title": self.title,
            "album": self.album,
            "duration": self.duration,
            "source": self.source,
            "source_id": self.source_id,
            "url": self.url,
        }


@dataclass
class ResolvedPlaylist:
    title: str = ""
    tracks: list[DropTrack] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Yandex
# ---------------------------------------------------------------------------


class YandexApi(Protocol):
    def track(self, track_id: str) -> dict: ...

    def album_tracks(self, album_id: str) -> list[dict]: ...

    def playlist_tracks(self, owner: str, kind: str) -> list[dict]: ...


def yandex_track(raw: dict) -> DropTrack:
    from swingmusic.library.yandex import normalize_track

    norm = normalize_track(raw)
    if not norm["title"]:
        raise ResolveError("Yandex returned a track without a title")
    return DropTrack(
        artist=norm["artist"] or "Unknown Artist",
        title=norm["title"],
        album=norm["album"],
        duration=norm["duration"],
        source="yandex",
        source_id=norm["id"],
        url=norm["url"],
        cover=norm["cover"],
    )


def resolve_yandex(url: str, api: YandexApi) -> ResolvedPlaylist:
    from swingmusic.library.yandex import parse_yandex_url

    kind, ident, owner = parse_yandex_url(url)

    if kind == "track":
        return ResolvedPlaylist(tracks=[yandex_track(api.track(ident))])

    if kind == "album":
        raw = api.album_tracks(ident)
        tracks = [yandex_track(t) for t in raw if t.get("title")]
        return ResolvedPlaylist(tracks=tracks)

    raw = api.playlist_tracks(owner, ident)
    tracks = [yandex_track(t) for t in raw if t and t.get("title")]
    return ResolvedPlaylist(tracks=tracks)


# ---------------------------------------------------------------------------
# yt-dlp (SoundCloud / YouTube)
# ---------------------------------------------------------------------------

SOUNDCLOUD_HOSTS = ("soundcloud.com", "on.soundcloud.com", "m.soundcloud.com")
YOUTUBE_HOSTS = ("youtube.com", "youtu.be", "music.youtube.com")


def is_soundcloud(url: str) -> bool:
    return any(host in url for host in SOUNDCLOUD_HOSTS)


def is_youtube(url: str) -> bool:
    return any(host in url for host in YOUTUBE_HOSTS)


def run_ytdlp_json(url: str, timeout: int = 300) -> dict:
    cmd = ["yt-dlp", "-J", "--no-warnings", "--flat-playlist", url]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
    except FileNotFoundError as e:
        raise ResolveError("yt-dlp is not installed on the server") from e
    except subprocess.TimeoutExpired as e:
        raise ResolveError("yt-dlp timed out") from e

    if proc.returncode != 0:
        err = (proc.stderr or "").strip().splitlines()
        raise ResolveError(err[-1][:300] if err else "yt-dlp failed")

    try:
        return json.loads(proc.stdout)
    except ValueError as e:
        raise ResolveError("yt-dlp returned invalid JSON") from e


def resolve_ytdlp(url: str, data: dict, source: str) -> ResolvedPlaylist:
    entries = data.get("entries") or [data]
    playlist_title = data.get("title") if data.get("entries") else ""
    tracks: list[DropTrack] = []

    for entry in entries:
        if not entry:
            continue
        title = entry.get("title") or ""
        if not title:
            continue
        tracks.append(
            DropTrack(
                artist=entry.get("uploader")
                or entry.get("channel")
                or entry.get("artist")
                or "Unknown Artist",
                title=title,
                album=playlist_title or "",
                duration=int(entry.get("duration") or 0),
                source=source,
                source_id=str(entry.get("id") or ""),
                url=entry.get("webpage_url") or entry.get("url") or url,
                cover=entry.get("thumbnail") or "",
            )
        )

    if not tracks:
        raise ResolveError("the link contains no tracks")
    return ResolvedPlaylist(title=playlist_title or "", tracks=tracks)


# ---------------------------------------------------------------------------
# Router
# ---------------------------------------------------------------------------


class Resolver:
    """
    :param yandex: Yandex API client (``None`` when ``YM_TOKEN`` is missing)
    :param ytdlp_json: callable ``url -> parsed dict`` (defaults to yt-dlp)
    """

    def __init__(
        self, yandex: YandexApi | None = None, ytdlp_json: Callable[[str], dict] | None = None
    ):
        self.yandex = yandex
        self.ytdlp_json = ytdlp_json or run_ytdlp_json

    def resolve(self, url: str) -> ResolvedPlaylist:
        url = (url or "").strip()
        if not url:
            raise ResolveError("empty link")

        if not re.match(r"^https?://", url):
            url = "https://" + url

        from swingmusic.library.yandex import is_yandex_url

        if is_yandex_url(url):
            if self.yandex is None:
                raise ResolveError("YM_TOKEN is not configured; Yandex links are unavailable")
            return resolve_yandex(url, self.yandex)

        if is_soundcloud(url):
            return resolve_ytdlp(url, self.ytdlp_json(url), "soundcloud")

        if is_youtube(url):
            return resolve_ytdlp(url, self.ytdlp_json(url), "youtube")

        if "spotify.com" in url:
            raise ResolveError("Spotify links are not supported")

        raise ResolveError("unsupported link (SoundCloud, Yandex Music or YouTube only)")


def default_resolver() -> Resolver:
    from swingmusic.library import yandex as yandex_mod

    return Resolver(yandex=yandex_mod.client_or_none())


__all__ = [
    "DropTrack",
    "ResolvedPlaylist",
    "ResolveError",
    "Resolver",
    "default_resolver",
    "is_soundcloud",
    "is_youtube",
    "resolve_yandex",
    "run_ytdlp_json",
    "yandex_track",
]
