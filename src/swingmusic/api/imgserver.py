import threading
import time
from pathlib import Path

from flask_openapi3 import Tag
from flask_openapi3 import APIBlueprint
from pydantic import BaseModel, Field
from flask import make_response, send_file, send_from_directory

from swingmusic.settings import Defaults, Paths
from swingmusic.utils.threading import background
from PIL import Image, UnidentifiedImageError

# the picture served when nothing can be found; also how a fallback response
# is recognised (it is a regular 200 file response)
DEFAULT_FALLBACK = "default.webp"

bp_tag = Tag(
    name="Images", description="Image filenames are constructured as '{itemhash}.webp'"
)
api = APIBlueprint("imgserver", __name__, url_prefix="/img", abp_tags=[bp_tag])


@background
def cache_thumbnails(filepath: Path, trackhash: str):
    """
    Resizes the image and stores it in the cache directory.
    """
    image = Image.open(filepath)
    path = Path(Paths().image_cache_path)
    aspect_ratio = image.width / image.height

    sizes = {
        "xsmall": 64,
        "small": 96,
        "medium": 256,
        "large": 512,
    }

    for size, width in sizes.items():
        width = min(width, image.width)
        height = int(width / aspect_ratio)

        resized_path = path / size / (trackhash + ".webp")
        resized_path.parent.mkdir(parents=True, exist_ok=True)
        image.resize((width, height)).save(resized_path, format="webp")


def send_fallback_img(filename: str = "default.webp"):
    """
    Returns the fallback image from the assets folder.
    """
    from swingmusic.settings import AssetHandler

    # the assets are normally copied on startup; recreate them if missing
    # (also covers the tests, which build the app without running __main__)
    folder = Paths().assets_path
    img = Path(folder) / filename

    if not img.exists():
        AssetHandler.copy_assets_dir()
        folder = Paths().assets_path
        img = Path(folder) / filename

    if not img.exists():
        return "", 404

    # not cached, so the real image is fetched once it exists
    response = send_from_directory(folder, filename)
    response.headers["Cache-Control"] = "no-store"
    return response


def send_file_or_fallback(
    folder: str, filename: str, fallback: str = "default.webp", pathhash: str = ""
):
    """
    Returns the file from the folder or the fallback image.
    """
    fpath = Path(folder) / filename

    if fpath.exists():
        return send_from_directory(folder, filename)

    if pathhash != "":
        # INFO: Check if the image is in the cache
        # NOTE: the folder image ``cover.jpg`` must never be sent as-is under a
        # ``.webp`` name (``filename`` is the client's ``<albumhash>.webp``):
        # only images stored under their own file name qualify.
        cache_path = Paths().image_cache_path / fpath.parent.name / filename
        if cache_path.suffix == ".webp" and cache_path.exists():
            return send_from_directory(cache_path.parent, cache_path.name)

    return send_fallback_img(fallback)


def send_managed_cover(imgpath: str, size: str = "small", fallback: str = "default.webp"):
    """
    Track / album art from the server-side cover cache (tags -> folder image ->
    cover provider, see ``library.covers``). ``imgpath`` is what the web client
    uses everywhere: ``<albumhash>.webp?pathhash=<folder>``.

    A duplicate track (a different ``pathhash`` in the same album) shows the
    album cover as well, as before.
    """
    from urllib.parse import unquote

    from swingmusic.library.album_files import album_files_for
    from swingmusic.library.covers import default_cache, resolve_album_cover

    key, _, _query = unquote(imgpath).partition("?")
    albumhash = key[: -len(".webp")] if key.endswith(".webp") else key

    cache = default_cache()
    files = album_files_for(albumhash)
    want = size if size in ("xsmall", "small", "medium", "large") else "small"

    thumb = cache.thumb_path(albumhash, want)
    if thumb is None and files:
        # A GET must not block for the online provider: only what is local
        # (tags / folder image) is resolved here, the provider runs once,
        # non-blocking, in the background. Otherwise every tile would wait on
        # a network round trip.
        try:
            resolve_album_cover(albumhash, files, cache=cache, allow_online=False)
        except Exception:
            pass
        thumb = cache.thumb_path(albumhash, "small" if size in ("xsmall", "small") else "medium")

    if thumb is None and files:
        # nothing local: ask the provider once, in the background. Re-asking
        # within the retry window is pointless (the provider just failed) and
        # would hit the network on every tile of a cover-less library.
        now = time.time()
        if now - _cover_lookups.get(albumhash, 0.0) >= COVER_LOOKUP_RETRY_SECONDS:
            _resolve_cover_online_in_background(albumhash, cache)
        thumb = cache.thumb_path(albumhash, want)

    if thumb is not None:
        try:
            return send_file(thumb, mimetype="image/webp", conditional=True)
        except OSError:
            # removed between the lookup and the send (cache rebuild)
            pass

    response = send_fallback_img(fallback)
    if hasattr(response, "headers"):
        # lets clients/tests tell "no cover" from the default artwork
        response.headers["X-Cover-Fallback"] = "1"
    return response


_cover_lookups: dict[str, float] = {}
_cover_lookups_lock = threading.Lock()
COVER_LOOKUP_RETRY_SECONDS = 600


class ImagePath(BaseModel):
    imgpath: str = Field(
        description="The image filename",
        example=Defaults.API_ALBUMHASH + ".webp",
    )
    size: str = Field(
        default="large",
        description="The size of the image",
        example="large",
        enum=["large", "xsmall", "small", "medium", "original"],
    )


class ImageQuery(BaseModel):
    pathhash: str = Field(
        description="The path hash used to find the thumbnail",
        default="",
    )


# @api.get("/t/o/<imgpath>")
# def send_original_thumbnail(path: ImagePath):
#     """
#     Get original thumbnail
#     """
#     folder = Paths.get_original_thumb_path()
#     fpath = Path(folder) / path.imgpath

#     if fpath.exists():
#         return send_from_directory(folder, path.imgpath)

#     return send_fallback_img()


# TRACK THUMBNAILS
_THUMBNAIL_FOLDERS = {
    "large": lambda: Paths().lg_thumb_path,
    "xsmall": lambda: Paths().xsm_thumb_path,
    "small": lambda: Paths().sm_thumb_path,
    "medium": lambda: Paths().md_thumb_path,
    "original": lambda: Paths().og_thumb_path,
}


@background
def _resolve_cover_online(albumhash: str, cache) -> None:
    from swingmusic.library.album_files import album_files_for
    from swingmusic.library.covers import get_online_provider, resolve_album_cover

    try:
        resolve_album_cover(
            albumhash, album_files_for(albumhash), cache=cache, provider=get_online_provider()
        )
    except Exception:  # pragma: no cover - best effort
        pass


def _resolve_cover_online_in_background(albumhash: str, cache) -> None:
    """
    Starts (at most once per album per few minutes) the provider lookup.
    With ``YM_TOKEN`` configured the cover shows up on the next request.
    """
    now = time.time()
    with _cover_lookups_lock:
        if now - _cover_lookups.get(albumhash, 0.0) < COVER_LOOKUP_RETRY_SECONDS:
            return
        _cover_lookups[albumhash] = now
    _resolve_cover_online(albumhash, cache)


@api.get("/thumbnail/<imgpath>")
@api.get("/thumbnail/<size>/<imgpath>")
def send_thumbnail(path: ImagePath, query: ImageQuery):
    """
    Get thumbnail image

    Size options: large (500x500), xsmall (64px), small (96px), medium (256px)
    """
    size = path.size
    if size not in _THUMBNAIL_FOLDERS:
        size = "large"

    folder = _THUMBNAIL_FOLDERS[size]()
    # Only real (webp) pre-rendered thumbnails are served from this folder.
    # Historical installs copied ``cover.jpg`` bytes here under a ``.webp``
    # name; that file is not a valid webp and must not shadow the managed
    # cover. It is skipped, not deleted (the music
    # library may be read-only; this folder lives in the config dir anyway).
    pre = Path(folder) / path.imgpath
    served = None
    if pre.is_file() and pre.suffix.lower() == ".webp":
        try:
            with Image.open(pre) as probe:
                if probe.format == "WEBP":
                    served = send_file(pre, mimetype="image/webp", conditional=True)
        except (OSError, ValueError, UnidentifiedImageError):
            served = None  # broken file in the pre-render dir: fall through
    if served is None:
        # nothing pre-rendered: a plain 200 fallback is recognised by its
        # file name below (a 404 would short-circuit it)
        served = send_fallback_img(DEFAULT_FALLBACK)
    response = make_response(served)

    # nothing pre-rendered: serve the resolved cover (tags -> folder image ->
    # provider) from the cover cache, so tracks without embedded art (e.g.
    # SoundCloud / Yandex downloads) still get a picture. NOTE: the fallback
    # is a regular 200 response, so it is recognised by its file name.
    disposition = response.headers.get("Content-Disposition", "")
    is_fallback = getattr(response, "status_code", 200) >= 400 or (
        f"filename={DEFAULT_FALLBACK}" in disposition
    )
    if is_fallback:
        return send_managed_cover(path.imgpath, size, fallback=DEFAULT_FALLBACK)

    return response


# ARTISTS
@api.get("/artist/<imgpath>")
def send_lg_artist_image(path: ImagePath):
    """
    Get large artist image (500 x 500)
    """
    folder = Paths().lg_artist_img_path
    return send_file_or_fallback(str(folder), path.imgpath, "artist.webp")


@api.get("/artist/small/<imgpath>")
def send_sm_artist_image(path: ImagePath):
    """
    Get small artist image (128)
    """
    folder = Paths().sm_artist_img_path
    return send_file_or_fallback(str(folder), path.imgpath, "artist.webp")


@api.get("/artist/medium/<imgpath>")
def send_md_artist_image(path: ImagePath):
    """
    Get medium artist image (256px)
    """
    folder = Paths().md_artist_img_path
    return send_file_or_fallback(folder, path.imgpath, "artist.webp")


# PLAYLISTS
class PlaylistImagePath(BaseModel):
    imgpath: str = Field(
        description="The image path",
        example="1.webp",
    )


@api.get("/playlist/<imgpath>")
def send_playlist_image(path: PlaylistImagePath):
    """
    Get playlist image

    Images are constructed as '{playlist_id}.webp'
    """
    folder = Paths().playlist_img_path
    return send_file_or_fallback(folder, path.imgpath, "playlist.svg")


@api.get("/collection/<imgpath>")
def send_collection_image(path: PlaylistImagePath):
    """
    Get collection image
    """
    return send_file_or_fallback(Paths().img_path / "collections", path.imgpath, "playlist.svg")


# USERS
@api.get("/user/<imgpath>")
def send_user_image(path: PlaylistImagePath):
    """
    Get user image
    """
    return send_file_or_fallback(Paths().user_img_path, path.imgpath)


# MIXES
@api.get("/mix/medium/<imgpath>")
def send_md_mix_image(path: ImagePath):
    """
    Get medium mix image
    """
    folder = Paths().md_mixes_img_path
    return send_file_or_fallback(folder, path.imgpath, "playlist.svg")


@api.get("/mix/small/<imgpath>")
def send_sm_mix_image(path: ImagePath):
    """
    Get small mix image
    """
    folder = Paths().sm_mixes_img_path
    return send_file_or_fallback(folder, path.imgpath, "playlist.svg")
