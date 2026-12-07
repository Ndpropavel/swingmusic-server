import logging
import os
from pathlib import Path

from flask_openapi3 import Tag
from flask_openapi3 import APIBlueprint
from pydantic import BaseModel, Field

from swingmusic.store.tracks import TrackStore
from swingmusic.api.apischemas import TrackHashSchema
from swingmusic.utils.paths import is_path_within_root_dirs
from swingmusic.lib.lyrics import (
    get_lyrics_file,
    get_lyrics_from_duplicates,
    get_lyrics_from_tags,
)
from swingmusic.library.lyrics import (
    LyricsResult,
    LyricsTrack,
    find_by_pathhash,
    get_lyrics,
    is_absolute_path,
)
from swingmusic.settings import Defaults

log = logging.getLogger(__name__)

bp_tag = Tag(name="Lyrics", description="Get lyrics")
api = APIBlueprint("api_lyrics", __name__, url_prefix="/api/lyrics", abp_tags=[bp_tag])


class SendLyricsBody(TrackHashSchema):
    filepath: str = Field(description="The path to the file")


@api.post("")
def send_lyrics(body: SendLyricsBody):
    """
    Returns the lyrics for a track
    """
    # 1. try to get lyrics by .lrc / .elrc file
    # 2. try to get lyrics by extra key
    # 3. try to get by duplicates
    # 4. iter plugins

    filepath = body.filepath
    trackhash = body.trackhash

    if filepath and not is_path_within_root_dirs(filepath):
        return {"error": "No lyrics found"}

    # get copyright first
    copyright = ""
    if entry := TrackStore.trackhashmap.get(trackhash, None):
        for track in entry.tracks:
            copyright = track.copyright

            if copyright:
                break

    lyrics = get_lyrics_file(filepath)

    if not lyrics:
        lyrics = get_lyrics_from_tags(trackhash)  # type: ignore

    if not lyrics:
        lyrics = get_lyrics_from_duplicates(filepath, trackhash)

    # check lyrics plugins

    if not lyrics:
        return {"error": "No lyrics found"}

    if lyrics.is_synced:
        text = lyrics.format_synced_lyrics()
    else:
        text = lyrics.format_unsynced_lyrics()

    return {"lyrics": text, "synced": lyrics.is_synced, "copyright": copyright}, 200


def _lookup_track(track_id: str):
    """
    Finds an indexed track by trackhash (``track_id``), by sqlite id when the
    value is numeric and matches a row, or by raw filepath (must be inside the
    root dirs). Returns the Track object or None.
    """
    from pathlib import Path

    track = TrackStore.get_track(track_id)
    if track is not None:
        return track

    if os.path.isabs(track_id):
        if is_path_within_root_dirs(track_id):
            target = Path(track_id).resolve()
            for candidate in TrackStore.get_flat_list():
                if Path(candidate.filepath).resolve() == target:
                    return candidate
        return None

    if track_id.isdigit():
        wanted = int(track_id)
        for candidate in TrackStore.get_flat_list():
            if candidate.id == wanted:
                return candidate

    # the client's ``<hash>.webp?pathhash=<hash>`` image value
    from swingmusic.library.lyrics import clean_pathhash

    cleaned = clean_pathhash(track_id)
    if cleaned != track_id:
        for candidate in TrackStore.get_flat_list():
            if candidate.pathhash == cleaned or candidate.albumhash == cleaned:
                return candidate

    return None


def _all_tracks() -> list[LyricsTrack]:
    return [
        LyricsTrack(
            trackhash=t.trackhash,
            filepath=t.filepath,
            artists=", ".join(a["name"] for a in t.artists),
            title=t.title,
            album=t.album,
            duration=int(t.duration or 0),
            pathhash=getattr(t, "pathhash", "") or "",
            albumhash=getattr(t, "albumhash", "") or "",
        )
        for t in TrackStore.get_flat_list()
    ]


def _duplicates_of(track) -> list[LyricsTrack]:
    group = TrackStore.trackhashmap.get(track.trackhash)
    if group is None:
        return []
    return [
        LyricsTrack(trackhash=t.trackhash, filepath=t.filepath)
        for t in group.tracks
        if t.filepath != track.filepath
    ]


class LyricsPath(BaseModel):
    track_id: str = Field(
        description="trackhash of the track (a numeric track id or an absolute "
        "file path inside the music folders also works)",
        example=Defaults.API_TRACKHASH,
    )


def _match_by_folder(tracks: list, folder_part: str, name: str) -> list:
    """
    Finds indexed tracks whose folder path ends with ``folder_part`` (the
    unhashed form of the client id, relative to a root or absolute).
    """
    wanted = folder_part.rstrip("/")
    found = []
    for t in tracks:
        folder = os.path.dirname(t.filepath)
        if os.path.basename(t.filepath) != name:
            continue
        if folder == wanted or folder.endswith("/" + wanted):
            found.append(t)
    return found


def _match_by_filepath(track_id: str):
    """
    Resolves a filesystem path (absolute, ``$home/...``, ``~`` or relative to
    a root) to an indexed track. Paths outside the roots are refused.
    """
    if not track_id or "/" not in track_id:
        return None

    candidates = [track_id]
    if track_id.startswith("$home/"):
        candidates.append(str(Path.home() / track_id[len("$home/") :]))
    if track_id.startswith("~"):
        candidates.append(os.path.expanduser(track_id))

    from swingmusic.config import UserConfig

    roots = [r for r in UserConfig().rootDirs if r != "$home"]
    for c in candidates:
        try:
            resolved = Path(c).resolve()
        except OSError:
            continue
        if not resolved.exists():
            continue
        if not is_path_within_root_dirs(str(resolved)):
            continue
        return _lookup_track(str(resolved))

    if os.path.isabs(candidates[0]):
        return None

    for root in roots:
        for c in candidates:
            if is_path_within_root_dirs(str(Path(root) / c)):
                track = _lookup_track(str(Path(root) / c))
                if track is not None:
                    return track
    return None


def _lyrics_track(track) -> LyricsTrack:
    if isinstance(track, LyricsTrack):
        return track
    return LyricsTrack(
        trackhash=track.trackhash,
        filepath=track.filepath,
        artists=", ".join(a["name"] for a in track.artists),
        title=track.title,
        album=track.album,
        duration=int(track.duration or 0),
        copyright=track.copyright or "",
        extra=track.extra or {},
        pathhash=getattr(track, "pathhash", "") or "",
        albumhash=getattr(track, "albumhash", "") or "",
    )


@api.get("/<path:track_id>")
def get_lyrics_by_track_id(path: LyricsPath):
    """
    Lyrics for a track, served and cached by the server.

    ``track_id`` is the path part after ``/api/lyrics/``: a trackhash, the web
    client's ``<pathhash>/<filename>`` pair, a numeric track id, or an absolute
    file path inside the music folders (url-encoded).

    Resolution: ``.lrc`` next to the file -> tags -> duplicate ``.lrc`` ->
    Yandex Music (plain, cached). A track without lyrics returns
    ``{"status": "not_found", "lines": [], ...}`` with HTTP 200.
    """
    track_id = path.track_id
    parts = [p for p in track_id.split("/") if p]
    track = None

    if not is_absolute_path(track_id) and len(parts) >= 2:
        # the client's ``<pathhash>/<filename>`` id (also ``<albumhash>/<filename>``)
        all_tracks = _all_tracks()
        track = find_by_pathhash(all_tracks, parts[-2], parts[-1])
        if track is None:
            candidates = _match_by_folder(all_tracks, "/".join(parts[:-1]), parts[-1])
            track = candidates[0] if len(candidates) == 1 else None

    if track is None and not is_absolute_path(track_id):
        # a trackhash, a numeric id, or the client's ``image`` value
        track = _lookup_track(track_id)

    # a raw filesystem path: absolute, ``$home/...`` or a relative path that
    # exists -- must still be inside one of the configured roots
    if track is None:
        track = _match_by_filepath(track_id)

    if track is None:
        # not indexed: still a valid "nothing to show" answer, not an error
        result = LyricsResult()
        return {**result.as_dict(), "reason": "track_not_found"}

    lyrics_track = _lyrics_track(track)

    try:
        result = get_lyrics(lyrics_track, duplicates=_duplicates_of(track))
    except Exception as e:  # never break the player because of lyrics
        log.warning("lyrics lookup failed for %s: %s", track.filepath, e)
        result = None

    if result is None:
        return LyricsResult().as_dict()

    return result.as_dict()


@api.post("/check")
def check_lyrics(body: SendLyricsBody):
    """
    Checks if lyrics file or tag exists for a track
    """
    result = send_lyrics(body)

    if "error" in result:
        return {"exists": False}
    else:
        return {"exists": True}, 200
