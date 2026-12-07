"""
Album cover resolution and cache.

Resolution order for an album cover:

1. embedded artwork in any of the album's audio files (tags);
2. ``cover.*`` / ``folder.*`` / ``front.*`` (or any ranked image) in the album
   folder on disk;
3. an online provider (Yandex Music by (artist, title) search).

The resolved image and all resized variants are cached in the *config
directory* (``<CONFIG_DIR>/swingmusic/covers``), never next to the audio files,
so a read-only music mount works fine.

Invalidation: the cache remembers the mtime/size of the source it was built
from (audio file or folder image). When that changes the cache entry is rebuilt.

The online provider is looked up lazily and can be mocked in tests through
:func:`set_online_provider`. No network is touched unless
``allow_online=True`` and a provider is configured (``YM_TOKEN``).
"""

from __future__ import annotations

import hashlib
import io
import json
import logging
import os
import threading
from datetime import datetime
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Callable, Iterable

from PIL import Image, UnidentifiedImageError, WebPImagePlugin  # noqa: F401  (registers the webp handler)

from swingmusic.settings import Defaults, Paths

log = logging.getLogger(__name__)

# filenames that are commonly used for folder covers
COVER_FILENAMES = ("cover", "folder", "front", "album", "albumart", "artwork")

THUMB_SIZES = {
    "xsmall": Defaults.XSM_THUMB_SIZE,
    "small": Defaults.SM_THUMB_SIZE,
    "medium": Defaults.MD_THUMB_SIZE,
    "large": Defaults.LG_THUMB_SIZE,
    "original": Defaults.OG_THUMB_SIZE,
}

_locks: dict[str, threading.Lock] = {}
_locks_guard = threading.Lock()


def file_key(filepath: str, mtime: float | None = None, size: int | None = None) -> str:
    """
    Stable cache key for a single audio file. Uses mtime only by default
    (cheap); ``size`` can be added for stronger invalidation.
    """
    if mtime is None:
        try:
            mtime = os.path.getmtime(filepath)
        except OSError:
            mtime = 0
    if size is None:
        try:
            size = os.path.getsize(filepath)
        except OSError:
            size = 0
    raw = f"{filepath}|{int(mtime)}|{size}"
    return hashlib.md5(raw.encode("utf-8", "surrogateescape")).hexdigest()[:20]


def _get_lock(key: str) -> threading.Lock:
    with _locks_guard:
        lock = _locks.get(key)
        if lock is None:
            lock = _locks[key] = threading.Lock()
        return lock


@dataclass
class CoverSource:
    """
    Where the original cover image bytes came from.
    """

    kind: str  # "tag" | "folder" | "online" | "none"
    data: bytes | None = None
    origin: str = ""  # filepath of the audio file / folder image / url
    # image content the thumbnail was built from (audio file or folder image)
    source_key: str = ""


# ---------------------------------------------------------------------------
# Step 1: embedded artwork
# ---------------------------------------------------------------------------


def read_tag_cover(filepath: str) -> bytes | None:
    from tinytag import TinyTag

    try:
        tags = TinyTag.get(filepath, image=True)
    except Exception as e:  # tinytag raises a variety of errors on broken files
        log.debug("cover: cannot read tags of %s: %s", filepath, e)
        return None

    try:
        image = tags.images.any
    except Exception:
        return None

    if image and image.data:
        return image.data
    return None


def tag_image_modified(filepath: str) -> float | None:
    """
    When the file's embedded artwork was written (ID3v2 ``TDRC`` / ``date``),
    or ``None``. Used to decide if a cached tag cover is still current.
    """
    from tinytag import TinyTag

    try:
        tags = TinyTag.get(filepath, image=False)
    except Exception:
        return None

    # TinyTag 1.x: ``year`` ("2024") / ``other["date"]``; 2.x: ``other["year"]``,
    # an ID3v2.4 TDRC timestamp ("2024-05-01T10:00:00") that changes whenever
    # the tag is rewritten.
    other = getattr(tags, "other", None) or {}
    candidates: list = []
    if isinstance(other, dict):
        for name in ("date", "year", "DRC", "TDRC"):
            value = other.get(name)
            if value:
                candidates.append(value)
    if getattr(tags, "year", None):
        candidates.append(tags.year)

    for value in candidates:
        if isinstance(value, (list, tuple)):
            value = value[0] if value else None
        if not value:
            continue
        text = str(value)
        if not (len(text) >= 4 and text[:4].isdigit()):
            continue
        if "T" in text:
            # TDRC timestamp: epoch of the local wall-clock moment
            try:
                return datetime.fromisoformat(text).timestamp()
            except ValueError:
                pass
            text = text.split("T", 1)[0]
        try:
            return datetime.strptime(text[:10], "%Y-%m-%d").timestamp()
        except ValueError:
            pass
        try:
            # a plain year carries no time of day
            return float(int(text[:4]))
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# Step 2: images in the album folder
# ---------------------------------------------------------------------------


def folder_cover(folder: str | os.PathLike) -> Path | None:
    """
    ``cover.jpg`` / ``folder.jpg`` (any common image extension) first, then the
    best ranked image in the folder (reuses ``lib.coverart`` scoring).
    """
    from swingmusic.lib.coverart import IMAGE_EXTENSIONS, find_best_cover

    folder_path = Path(folder)
    if not folder_path.is_dir():
        return None

    for stem in COVER_FILENAMES:
        for ext in sorted(IMAGE_EXTENSIONS):
            candidate = folder_path / f"{stem}{ext}"
            if candidate.is_file():
                return candidate
            # case-insensitive filesystems of the source, e.g. Cover.JPG
            upper = folder_path / f"{stem.upper()}{ext}"
            if upper.is_file():
                return upper

    try:
        return find_best_cover(folder_path)
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Step 3: online provider
# ---------------------------------------------------------------------------

OnlineProvider = Callable[[str, str, str], bytes | None]
_online_provider: OnlineProvider | None = None
# True once ``set_online_provider`` was called: the override (even a ``None``
# provider) stays until ``reset_online_provider``
_provider_override = False


def set_online_provider(provider: OnlineProvider | None) -> None:
    """
    Override the online cover provider (tests / custom deployments).
    ``None`` restores the built-in Yandex-based provider.
    """
    global _online_provider, _provider_override
    _online_provider = provider
    _provider_override = provider is not None


def reset_online_provider() -> None:
    """Drop the override: back to the built-in provider."""
    set_online_provider(None)


def get_online_provider() -> OnlineProvider | None:
    global _online_provider
    # ``set_online_provider`` replaces the provider (tests pass a lambda);
    # ``None`` means "use the built-in one"
    return _online_provider if _provider_override else get_default_provider()


def get_default_provider() -> OnlineProvider | None:
    from swingmusic.library import yandex

    if not yandex.is_configured():
        return None

    def provider(artist: str, title: str, album: str) -> bytes | None:
        client = yandex.YandexClient()
        results = client.search_tracks(f"{artist} {title}".strip(), limit=5)
        if not results:
            return None
        url = yandex.normalize_track(results[0])["cover"]
        if not url:
            return None
        import requests

        resp = requests.get(url, timeout=20)
        if resp.ok and resp.content:
            return resp.content
        return None

    return provider


# ---------------------------------------------------------------------------
# Cache
# ---------------------------------------------------------------------------


def covers_dir() -> Path:
    return Paths().covers_path


class CoverCache:
    """
    Persistent cover cache in the config directory.

    Layout::

        covers/albums/<albumhash>/<key>.jpg     resolved original (optional)
        covers/thumbs/<albumhash>/<size>.webp   resized variants
        covers/thumbs/<albumhash>/meta.json     source info (for invalidation)

    ``key`` is derived from the files the cover was resolved from.
    """

    def __init__(self, root: Path | None = None):
        self.root = Path(root) if root is not None else covers_dir()

    # -- paths
    def album_dir(self, albumhash: str) -> Path:
        return self.root / "albums" / albumhash

    def thumb_dir(self, albumhash: str) -> Path:
        return self.root / "thumbs" / albumhash

    def meta_path(self, albumhash: str) -> Path:
        return self.thumb_dir(albumhash) / "meta.json"

    def read_meta(self, albumhash: str) -> dict | None:
        try:
            return json.loads(self.meta_path(albumhash).read_text())
        except (OSError, ValueError):
            return None

    def write_meta(self, albumhash: str, meta: dict) -> None:
        path = self.meta_path(albumhash)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(meta))
        os.replace(tmp, path)

    def is_valid(self, albumhash: str, source_key: str) -> bool:
        meta = self.read_meta(albumhash)
        if not meta or meta.get("source_key") != source_key:
            return False
        for size in THUMB_SIZES:
            if not (self.thumb_dir(albumhash) / f"{size}.webp").is_file():
                return False
        return True

    # -- thumbnails
    def save_thumbnails(self, albumhash: str, data: bytes) -> bool:
        """
        Writes all size variants for the image bytes. Returns False when the
        data is not a decodable image.
        """
        try:
            image = Image.open(BytesIO(data))
            image.load()
        except (UnidentifiedImageError, OSError, ValueError):
            return False

        if image.mode not in ("RGB", "L"):
            image = image.convert("RGB")

        out = self.thumb_dir(albumhash)
        out.mkdir(parents=True, exist_ok=True)
        width, height = image.size
        ratio = width / height if height else 1

        for size, target in THUMB_SIZES.items():
            if width <= target:
                img = image
            else:
                img = image.resize((target, max(1, int(target / ratio))), Image.LANCZOS)
            tmp = out / f".{size}.webp.tmp"
            img.save(tmp, "webp")
            os.replace(tmp, out / f"{size}.webp")

        return True

    def store(
        self,
        albumhash: str,
        data: bytes,
        *,
        source_key: str,
        source: CoverSource | None = None,
        extra: dict | None = None,
    ) -> bool:
        if not self.save_thumbnails(albumhash, data):
            return False
        self.write_meta(
            albumhash,
            {
                "source_key": source_key,
                "kind": source.kind if source else "unknown",
                "origin": source.origin if source else "",
                **(extra or {}),
            },
        )
        self.build_cards(albumhash)
        return True

    def thumb_path(self, albumhash: str, size: str = "large") -> Path | None:
        if size not in THUMB_SIZES:
            size = "large"
        path = self.thumb_dir(albumhash) / f"{size}.webp"
        return path if path.is_file() else None

    def cards_dir(self) -> Path:
        return self.root / "cards"

    def card_path(self, albumhash: str, size: str = "medium") -> Path | None:
        """
        Single square card image used by the web client grid
        (``covers/cards/<albumhash>-<size>.webp``).
        """
        if size not in THUMB_SIZES:
            size = "medium"
        path = self.cards_dir() / f"{albumhash}-{size}.webp"
        return path if path.is_file() else None

    def build_cards(self, albumhash: str) -> bool:
        """
        Builds square cards (cropped to the centre) from the cached large
        thumbnail. Returns False when there is no cached cover.
        """
        large = self.thumb_path(albumhash, "large")
        if large is None:
            return False
        with Image.open(large) as image:
            image = image.convert("RGB")
            width, height = image.size
            side = min(width, height)
            box = (
                (width - side) // 2,
                (height - side) // 2,
                (width + side) // 2,
                (height + side) // 2,
            )
            square = image.crop(box)

            self.cards_dir().mkdir(parents=True, exist_ok=True)
            for size in ("small", "medium"):
                target = THUMB_SIZES[size] if size != "medium" else Defaults.MD_THUMB_SIZE
                resized = (
                    square.resize((target, target), Image.LANCZOS)
                    if square.width > target
                    else square
                )
                tmp = self.cards_dir() / f".{albumhash}-{size}.webp.tmp"
                resized.save(tmp, "webp")
                os.replace(tmp, self.cards_dir() / f"{albumhash}-{size}.webp")
        return True

    def remove(self, albumhash: str) -> None:
        import shutil

        for base in (self.thumb_dir(albumhash), self.album_dir(albumhash)):
            if base.exists():
                shutil.rmtree(base, ignore_errors=True)


_default_cache: CoverCache | None = None


def default_cache() -> CoverCache:
    global _default_cache
    if _default_cache is None:
        _default_cache = CoverCache()
    return _default_cache


def set_default_cache(cache: CoverCache | None) -> None:
    """Replace the process-wide cache (used by tests)."""
    global _default_cache
    _default_cache = cache


# ---------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------


@dataclass
class AlbumFile:
    """Minimal description of an album's files, provider-agnostic."""

    filepath: str
    mtime: float
    size: int
    artist: str = ""
    title: str = ""
    album: str = ""


def _getmtime_safe(path: str) -> float:
    try:
        return os.path.getmtime(path)
    except OSError:
        return 0.0


def resolve_album_cover(
    albumhash: str,
    files: Iterable[AlbumFile],
    *,
    allow_online: bool = True,
    cache: CoverCache | None = None,
    provider: OnlineProvider | None = None,
    overwrite: bool = False,
) -> str:
    """
    Ensures the album's cover is cached and returns the cache source key that
    identifies the resolved cover ("" when no cover could be found).

    Never raises for "no cover": callers get an empty string and deal with it.
    """
    files = list(files)
    cache = cache or default_cache()
    lock = _get_lock(f"cover:{albumhash}")

    with lock:
        existing = cache.read_meta(albumhash)
        if existing and not overwrite and _existing_still_valid(existing, files):
            return existing.get("source_key", "")

        source = find_cover_source(files, allow_online=allow_online, provider=provider)

        if source.data is None:
            return ""

        source_key = source_key_for(source, files)
        extra = {"tag_modified": tag_image_modified(source.origin)} if source.kind == "tag" else {}
        if cache.store(albumhash, source.data, source_key=source_key, source=source, extra=extra):
            return source_key
        return ""


def _existing_still_valid(meta: dict, files: list[AlbumFile]) -> bool:
    """
    A cached cover stays valid while it is still the cover the album would
    get now: the file (or folder image) it was built from must still exist in
    the album and must not have been replaced since (``source_key`` encodes
    filepath+mtime+size and is recomputed from the current album files), and
    a tag cover must still win over a folder image / provider.
    """
    source_key = meta.get("source_key") or ""
    if not source_key or not files:
        return False

    current = {(f.filepath, file_key(f.filepath, f.mtime, f.size)) for f in files if f.filepath}

    if meta.get("kind") == "tag":
        origin = meta.get("origin") or ""
        # the tagged file must still be part of the album with the same content
        if (origin, source_key) not in current:
            return False
        cached_at = meta.get("tag_modified")
        current_tag = tag_image_modified(origin)
        if cached_at is not None and current_tag is not None and current_tag != cached_at:
            return False
        return True

    if meta.get("kind") == "folder":
        origin = meta.get("origin") or ""
        if not os.path.isfile(origin) or file_key(origin) != source_key:
            return False
        # a file with embedded art wins over a folder image: only keep the
        # folder cover while no album file could provide tag art
        return not _any_tag_cover(files)

    if meta.get("kind") == "online":
        origin = meta.get("origin") or ""
        # still the same artist/title/album and still nothing better locally
        return origin == _online_origin(files[0]) and not _any_tag_cover(files)

    return False


def _online_origin(f: AlbumFile) -> str:
    return f"{f.artist}|{f.title}|{f.album}".lower()


def _any_tag_cover(files: list[AlbumFile]) -> bool:
    """
    Cheap probe (tag header only, no image bytes): does any album file carry
    embedded artwork now? On read-only mounts the stored tag date may be
    missing, so this is a read-only safety net for cover precedence.
    """
    for f in files:
        if f.filepath and tag_image_modified(f.filepath) is not None:
            return True
    return False


def find_cover_source(
    files: list[AlbumFile],
    *,
    allow_online: bool = True,
    provider: OnlineProvider | None = None,
) -> CoverSource:
    # 1. embedded artwork
    for f in files:
        if not f.filepath:
            continue
        data = read_tag_cover(f.filepath)
        if data:
            return CoverSource(
                kind="tag",
                data=data,
                origin=f.filepath,
                source_key=file_key(f.filepath, f.mtime, f.size),
            )

    # 2. folder image
    folders: list[str] = []
    for f in files:
        folder = os.path.dirname(f.filepath)
        if folder and folder not in folders:
            folders.append(folder)

    # a row without a file (e.g. cover lookup by folder path) carries the
    # folder itself in ``album``
    for f in files:
        if not f.filepath and f.album and f.album not in folders:
            folders.append(f.album)

    for folder in folders:
        image = folder_cover(folder)
        if image is not None:
            try:
                data = image.read_bytes()
            except OSError:
                continue
            return CoverSource(
                kind="folder",
                data=data,
                origin=str(image),
                source_key=file_key(str(image)),
            )

    # 3. online provider
    if allow_online and files:
        provider = provider or get_online_provider()
        if provider is not None:
            f = files[0]
            try:
                data = provider(f.artist, f.title, f.album)
            except Exception as e:  # provider failures must not break indexing
                log.warning("cover provider failed for %s - %s: %s", f.artist, f.title, e)
                data = None
            if data:
                origin = f"{f.artist}|{f.title}|{f.album}".lower()
                return CoverSource(
                    kind="online", data=data, origin=origin, source_key=file_key(origin)
                )

    return CoverSource(kind="none")


def source_key_for(source: CoverSource, files: list[AlbumFile]) -> str:
    return source.source_key


def clear_locks() -> None:
    """Test helper: drop in-process locks."""
    with _locks_guard:
        _locks.clear()


__all__ = [
    "AlbumFile",
    "CoverCache",
    "CoverSource",
    "THUMB_SIZES",
    "default_cache",
    "file_key",
    "find_cover_source",
    "folder_cover",
    "get_default_provider",
    "get_online_provider",
    "reset_online_provider",
    "read_tag_cover",
    "resolve_album_cover",
    "set_default_cache",
    "set_online_provider",
]

# unused import guard (io kept for downstream users of this module)
_ = io
