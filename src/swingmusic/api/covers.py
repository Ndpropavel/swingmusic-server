"""
Cover art API.

* ``GET /api/covers/<albumhash>?size=small|medium|large`` -- square WebP card
  used by the grid of the web client (falls back to a blurred/coloured
  placeholder when there is no artwork);
* ``GET /api/covers/<albumhash>/thumb?size=...`` -- aspect-preserving cover.

Resolution (tags -> folder image -> online provider) and caching in the config
directory happen lazily on first request, so albums that had no embedded
artwork (SoundCloud / Yandex downloads) get a cover without any manual step.
"""

import io
from pathlib import Path

from flask import Response, send_file
from flask_openapi3 import APIBlueprint, Tag
from pydantic import BaseModel, Field
from PIL import Image, ImageDraw

from swingmusic.library.album_files import album_files_for
from swingmusic.library.covers import (
    AlbumFile,
    CoverCache,
    default_cache,
    resolve_album_cover,
)

bp_tag = Tag(name="Covers", description="Album cover art")
api = APIBlueprint("api_covers", __name__, url_prefix="/api/covers", abp_tags=[bp_tag])

ALLOWED_SIZES = ("xsmall", "small", "medium", "large")
CARD_PX = {"xsmall": 64, "small": 96, "medium": 256, "large": 512}

# deterministic pastel placeholder colours, so an album always looks the same
PLACEHOLDER_COLORS = (
    (72, 86, 120),
    (96, 70, 110),
    (70, 104, 96),
    (120, 92, 64),
    (94, 76, 120),
    (64, 96, 120),
)


class CoverPath(BaseModel):
    albumhash: str = Field(description="Album hash", example="bfe300e966")


class CoverQuery(BaseModel):
    size: str = Field(default="medium", description="Cover size", enum=list(ALLOWED_SIZES))


def _resolve_keys(key: str) -> list[str]:
    """
    The path variable may be an albumhash, a trackhash or a folder pathhash --
    the web client uses all three as tiles. Yields candidate albumhashes.
    """
    from swingmusic.store.albums import AlbumStore
    from swingmusic.store.tracks import TrackStore

    keys: list[str] = []

    if key in AlbumStore.albummap:
        keys.append(key)

    group = TrackStore.trackhashmap.get(key)
    if group is not None:
        for track in group.tracks:
            if track.albumhash not in keys:
                keys.append(track.albumhash)

    if not keys:
        wanted = key.rstrip("/") + "/"
        for albumhash, entry in AlbumStore.albummap.items():
            tracks = TrackStore.get_tracks_by_trackhashes(entry.trackhashes)
            if any(t.folder == wanted for t in tracks):
                keys.append(albumhash)
                break

    return keys or [key]


def _ensure_cover(key: str, cache: CoverCache) -> str | None:
    """
    Makes sure a cover is cached for one of the candidate album keys and
    returns the key that actually has a cover.
    """
    for albumhash in _resolve_keys(key):
        if cache.read_meta(albumhash) is not None:
            return albumhash

        files: list[AlbumFile] = album_files_for(albumhash)
        if files and resolve_album_cover(albumhash, files, cache=cache):
            return albumhash

    return None


def _files_for_key(key: str) -> list[AlbumFile]:
    """Cover source when the album is not indexed yet: images in the folder."""
    return [AlbumFile(filepath="", mtime=0.0, size=0, artist="", title="", album=key)]


def placeholder(albumhash: str, px: int, cache_control: str = "public, max-age=600") -> Response:
    """
    A neutral square placeholder with the first letter block removed: a soft
    gradient-ish block tinted by the album hash.
    """
    seed = sum(ord(c) for c in albumhash) if albumhash else 0
    color = PLACEHOLDER_COLORS[seed % len(PLACEHOLDER_COLORS)]
    image = Image.new("RGB", (px, px), color)
    draw = ImageDraw.Draw(image)
    # simple "music note"-like glyph drawn with primitives (no font needed)
    unit = px / 10
    draw.ellipse((3 * unit, 6.5 * unit, 5 * unit, 8.5 * unit), outline=(255, 255, 255))
    draw.rectangle((4.7 * unit, 2.5 * unit, 5.1 * unit, 7.5 * unit), fill=(255, 255, 255))
    draw.rectangle((4.7 * unit, 2.5 * unit, 7 * unit, 3.2 * unit), fill=(255, 255, 255))
    buffer = io.BytesIO()
    image.save(buffer, "webp", quality=80)
    response = Response(buffer.getvalue(), mimetype="image/webp")
    response.headers["X-Cover-Fallback"] = "1"
    response.headers["Cache-Control"] = cache_control
    return response


@api.get("/<albumhash>")
def get_cover(path: CoverPath, query: CoverQuery):
    """
    Square cover card (cropped to the centre) as WebP.
    """
    size = query.size if query.size in ALLOWED_SIZES else "medium"
    cache: CoverCache = default_cache()

    card_size = size if size in ("small", "medium") else "medium"
    card = cache.card_path(path.albumhash, card_size)
    if card is None:
        found = _ensure_cover(path.albumhash, cache)
        if found is not None:
            path = path.model_copy(update={"albumhash": found})
            card = cache.card_path(found, card_size)

    if card is None:
        return placeholder(path.albumhash, CARD_PX[size])

    response = send_file(Path(card), mimetype="image/webp", conditional=True)
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response


@api.get("/<albumhash>/thumb")
def get_thumb(path: CoverPath, query: CoverQuery):
    """
    Aspect-preserving cover thumbnail as WebP.
    """
    size = query.size if query.size in ALLOWED_SIZES else "medium"
    cache: CoverCache = default_cache()

    thumb = cache.thumb_path(path.albumhash, size)
    if thumb is None:
        found = _ensure_cover(path.albumhash, cache)
        if found is not None:
            thumb = cache.thumb_path(found, size)

    if thumb is None:
        return placeholder(path.albumhash, CARD_PX[size], "public, max-age=60")

    response = send_file(Path(thumb), mimetype="image/webp", conditional=True)
    response.headers["Cache-Control"] = "public, max-age=86400"
    return response
