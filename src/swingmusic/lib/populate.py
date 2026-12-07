import functools
import os
from dataclasses import asdict
import multiprocessing as mp
from requests import ReadTimeout
from concurrent.futures import ProcessPoolExecutor
from requests import ConnectionError as RequestConnectionError
import logging

from swingmusic import settings
from swingmusic.lib.artistlib import CheckArtistImages
from swingmusic.models import Album, Artist
from swingmusic.models.lastfm import SimilarArtist
from swingmusic.models.track import Track
from swingmusic.store.albums import AlbumStore
from swingmusic.store.artists import ArtistStore
from swingmusic.utils.network import has_connection
from swingmusic.utils.progressbar import tqdm
from swingmusic.request.artists import fetch_similar_artists
from swingmusic.lib.colorlib import ProcessAlbumColors, ProcessArtistColors

from swingmusic.db.userdata import SimilarArtistTable
from swingmusic.library.covers import default_cache as covers_cache

log = logging.getLogger(__name__)


# INFO: Batches up to this size are processed in-process
INLINE_EXTRACT_LIMIT = 8


class CordinateMedia:
    """
    Cordinates the extracting of thumbnails and colors from local files
    """

    def __init__(self, instance_key: str, overwrite_track_thumbnails: bool = False):
        ProcessTrackThumbnails(overwrite_track_thumbnails=overwrite_track_thumbnails)
        ProcessAlbumColors()
        ProcessArtistColors()


class CordinateOnlineMedia:
    """
    Cordinates downloading artist images and similar artists
    """

    def __init__(self):
        if not has_connection():
            log.warning("No internet connection. Downloading artist images suspended!")
            return

        try:
            CheckArtistImages()
        except (RequestConnectionError, ReadTimeout) as e:
            log.error(
                "Internet connection lost. Downloading artist images suspended."
            )
            log.error(e)  # REVIEW More informations = good

        # Re-process the new artist images.
        ProcessArtistColors()

        print("Attempting to download similar artists...")
        FetchSimilarArtistsLastFM()


def get_image(tracks: list[Track], paths=None, overwrite_track_thumbnails: bool = False):
    """
    Resolves the cover for an album (tags -> folder image -> online provider)
    and stores the thumbnails in the config-dir cover cache.

    :param tracks: A list of Track objects of the album.
    :type tracks: list[Track]
    :return: None
    """

    if not tracks:
        return

    from swingmusic.library.covers import (
        AlbumFile,
        default_cache,
        resolve_album_cover,
    )

    albumhash = tracks[0].albumhash
    album = tracks[0].album
    files = []

    for track in tracks:
        try:
            stat = os.stat(track.filepath)
            mtime, size = stat.st_mtime, stat.st_size
        except OSError:
            mtime, size = float(track.last_mod or 0), 0

        files.append(
            AlbumFile(
                filepath=track.filepath,
                mtime=mtime,
                size=size,
                artist=", ".join(a["name"] for a in track.artists),
                title=track.title,
                album=album,
            )
        )

    try:
        resolve_album_cover(
            albumhash,
            files,
            overwrite=overwrite_track_thumbnails,
            cache=default_cache(),
        )
    except Exception as e:  # a broken cover must never abort the scan
        log.warning("cover resolve failed for album %s: %s", albumhash, e)


class ProcessTrackThumbnails:
    """
    Extracts the album art from all albums in album store.
    """

    def extract(self, albums: list[Album], overwrite_track_thumbnails: bool):
        """
        Extracts the album art with platform-specific logic.
        """

        cpus = max(1, os.cpu_count() // 2)

        albumsMap = ( AlbumStore.get_album_tracks(album.albumhash) for album in albums )

        if len(albums) <= INLINE_EXTRACT_LIMIT:
            for tracks in albumsMap:
                get_image(tracks, paths=settings.Paths(), overwrite_track_thumbnails=overwrite_track_thumbnails)
            return

        # Create process pool with worker function
        with mp.Pool(processes=cpus) as pool:
            worker = functools.partial(
                get_image,
                paths=settings.Paths(),
                overwrite_track_thumbnails=overwrite_track_thumbnails,
            )
            # Process files and track progress

            results = list(
                tqdm(
                    pool.imap_unordered(worker, albumsMap),
                    total=len(albums),
                    desc="Extracting track images",
                )
            )

            list(results)

    def __init__(self, overwrite_track_thumbnails: bool) -> None:
        """
        Filters out albums that already have thumbnails and
        extracts the thumbnail for the other albums.
        """
        cache = covers_cache()
        # read all the albums that already have a cached cover
        cards_root = cache.cards_dir()
        processed = set()

        if cards_root.exists():
            processed = {entry.stem for entry in cards_root.iterdir() if entry.is_file()}
        # filter out albums that already have thumbnails
        albums = filter(
            lambda album: album.albumhash not in processed,
            AlbumStore.get_flat_list(),
        )

        albums = list(albums)
        if not albums:
            return

        self.extract(albums, overwrite_track_thumbnails=overwrite_track_thumbnails)


def save_similar_artists(artist: Artist):
    """
    Downloads and saves similar artists to the database.
    """
    if SimilarArtistTable.exists(artist.artisthash):
        return

    artists = fetch_similar_artists(artist.name)

    # INFO: Nones mean there was a connection error
    if artists is None:
        return

    artist_ = SimilarArtist(artist.artisthash, artists)
    SimilarArtistTable.insert_one(asdict(artist_))


class FetchSimilarArtistsLastFM:
    """
    Fetches similar artists from LastFM using a thread pool.
    """

    def __init__(self) -> None:
        # read all artists from db
        storeArtists = ArtistStore.get_flat_list()
        processed = set(a.artisthash for a in SimilarArtistTable.get_all())

        # filter out artists that already have similar artists using generator
        def artist_generator():
            for artist in storeArtists:
                if artist.artisthash not in processed:
                    yield artist

        artists = list(artist_generator())
        if not artists:
            return

        cpus = max(1, os.cpu_count() // 2)

        with ProcessPoolExecutor(max_workers=cpus) as executor:
            try:
                # TODO: fix negative total length
                results = list(
                    tqdm(
                        executor.map(save_similar_artists, artist_generator()),
                        total=len(artists),
                        desc="Fetching similar artists",
                    )
                )

                list(results)
            # any exception that can be raised by the pool
            except Exception as e:
                log.warning(e)
                return
