"""
Download one resolved track: audio, then tags + cover + ``.lrc`` sidecar.

* Yandex: ``/tracks/<id>/download-info`` -> best bitrate (320 kbps with Plus)
  -> ``https://<host>/get-mp3/<s>/<ts><path>``.
* SoundCloud / YouTube: ``yt-dlp -x --audio-format mp3``.

``yt-dlp`` is a core dependency (``pyproject.toml``); when there is no
``yt-dlp`` console script (e.g. installed without scripts) the Python module
is used instead. ``ffmpeg`` must be on ``PATH`` (external program) for the mp3
conversion; without yt-dlp/ffmpeg the job fails with a per-track error such
as ``yt-dlp is not installed on the server``. Yandex Music downloads need
neither.

Files land in ``<MUSIC_DIR>/<artist>/<title>.<ext>`` (artists that would
overwrite an existing file get a counter suffix). All external tools and
network calls are injectable so tests never hit the network.

Every step after the audio is best-effort: a failing cover or lyrics lookup
must not fail the track.
"""

from __future__ import annotations

import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Protocol

from swingmusic.library.drop.resolver import DropTrack

log = logging.getLogger(__name__)

# characters that are illegal in file names on common filesystems. Each maps
# to "_"; the spaces around it are collapsed afterwards, so 'AC/DC' -> 'AC_DC'.
INVALID_CHARS = '\\/:*?"<>|' + "".join(chr(c) for c in range(32))
TRANSLATE_CHARS = str.maketrans({ch: "_" for ch in INVALID_CHARS})


def safe_name(name: str, maxlen: int = 120) -> str:
    name = (name or "").translate(TRANSLATE_CHARS)
    name = re.sub(r"\s+", " ", name).strip().strip(" ._")
    return name[:maxlen].strip(" ._").strip() or "Unknown"


def target_path(music_dir: str | os.PathLike, track: DropTrack, ext: str = "mp3") -> Path:
    """
    ``<music>/<artist>/<title>.<ext>``; a second copy of the same title in the
    same folder becomes ``<title> (2).<ext>`` instead of being overwritten.
    """
    folder = Path(music_dir) / safe_name(track.artist, 80)
    base = safe_name(track.title)
    candidate = folder / f"{base}.{ext}"
    counter = 2
    while candidate.exists():
        candidate = folder / f"{base} ({counter}).{ext}"
        counter += 1
    return candidate


@dataclass
class FetchResult:
    status: str  # "done" | "skip" | "error"
    path: str = ""
    reason: str = ""
    cover: bool = False
    lyrics: bool = False
    tagged: bool = False

    @property
    def detail(self) -> list[str]:
        out = []
        if self.cover:
            out.append("cover")
        if self.lyrics:
            out.append("lyrics")
        if self.tagged:
            out.append("tags")
        return out


class YandexDownloadApi(Protocol):
    def download_info(self, track_id: str) -> list[dict]: ...

    def search_tracks(self, text: str, limit: int = 10) -> list[dict]: ...

    def supplement_lyrics(self, track_id: str) -> str: ...


# ---------------------------------------------------------------------------
# Network helpers
# ---------------------------------------------------------------------------


def download_url_to_file(url: str, dest: Path, session=None, timeout: int = 120) -> None:
    import requests

    session = session or requests.Session()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + ".part")

    with session.get(
        url, stream=True, timeout=timeout, headers={"User-Agent": "Mozilla/5.0"}
    ) as resp:
        if not resp.ok:
            raise RuntimeError(f"HTTP {resp.status_code} for {url}")
        with open(tmp, "wb") as fh:
            for chunk in resp.iter_content(1 << 15):
                fh.write(chunk)

    if tmp.stat().st_size == 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("downloaded file is empty")
    os.replace(tmp, dest)


def download_yandex(track: DropTrack, dest: Path, api: YandexDownloadApi) -> None:
    from swingmusic.library.yandex import download_file_url

    infos = api.download_info(track.source_id)
    if not infos:
        raise RuntimeError("Yandex returned no download info")
    best = max(infos, key=lambda x: x.get("bitrateInKbps") or 0)
    info_url = best.get("downloadInfoUrl") or ""
    if not info_url:
        raise RuntimeError("Yandex download info has no url")

    file_url = download_file_url(info_url)
    download_url_to_file(file_url, dest)


def ytdlp_command() -> list[str] | None:
    """
    ``yt-dlp`` as a command: the console script when present, else the Python
    module of the same name (``python -m yt_dlp``), else None.
    """
    if (exe := shutil.which("yt-dlp")) is not None:
        return [exe]

    try:
        import yt_dlp  # noqa: F401
    except ImportError:
        return None

    return [sys.executable, "-m", "yt_dlp"]


def download_ytdlp(track: DropTrack, dest: Path) -> None:
    ytdlp = ytdlp_command()
    if ytdlp is None:
        raise RuntimeError("yt-dlp is not installed on the server")
    if shutil.which("ffmpeg") is None:
        raise RuntimeError("ffmpeg is not installed on the server (needed by yt-dlp)")
    tmpdir = Path(tempfile.mkdtemp(prefix="drop-"))
    try:
        cmd = [
            *ytdlp,
            "--no-warnings",
            "--no-progress",
            "-x",
            "--audio-format",
            "mp3",
            "--audio-quality",
            "0",
            "-P",
            str(tmpdir),
            "-o",
            "%(id)s.%(ext)s",
            track.url,
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
        if proc.returncode != 0:
            err = (proc.stderr or "").strip().splitlines()
            raise RuntimeError(err[-1][:300] if err else "yt-dlp failed")
        produced = sorted(tmpdir.glob("*.mp3"))
        if not produced:
            raise RuntimeError("yt-dlp produced no audio file")
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(produced[0]), dest)
    finally:
        shutil.rmtree(tmpdir, ignore_errors=True)


# ---------------------------------------------------------------------------
# Tagging
# ---------------------------------------------------------------------------


def write_tags(path: Path, track: DropTrack, cover_bytes: bytes | None = None) -> bool:
    """
    Writes title/artist/album (+ attached cover) with mutagen. Works for mp3
    and mp4/m4a; returns False for other containers (e.g. raw downloads).

    Downloaders always produce mp3, so an ID3 rewrite is the default path and
    does not need to decode the audio stream (robust for truncated files).
    """
    from mutagen import File as MutagenFile
    from mutagen.id3 import ID3

    suffix = path.suffix.lower()
    comment = track.url or track.source

    if suffix not in (".m4a", ".mp4", ".aac"):
        try:
            if path.read_bytes()[:3] == b"ID3":
                tags = ID3(str(path))
            else:
                tags = ID3()
        except OSError:
            return False
        _fill_id3(tags, track, cover_bytes, comment)
        tags.save(str(path))
        return True

    try:
        audio = MutagenFile(str(path), easy=False)
    except Exception as e:  # noqa: BLE001 - broken container
        log.debug("tagging: unreadable %s: %s", path, e)
        return False
    if audio is None:
        return False

    try:  # MP4 / M4A
        from mutagen.mp4 import MP4, MP4Cover

        if isinstance(audio, MP4):
            audio["\xa9nam"] = [track.title]
            audio["\xa9ART"] = [track.artist]
            if track.album:
                audio["\xa9alb"] = [track.album]
            audio["\xa9cmt"] = [comment]
            if cover_bytes:
                audio["covr"] = [MP4Cover(cover_bytes, imageformat=MP4Cover.FORMAT_JPEG)]
            audio.save()
            return True
    except Exception as e:  # noqa: BLE001 - tagging must never be fatal
        log.debug("mp4 tagging failed: %s", e)

    return False


def _fill_id3(tags, track: DropTrack, cover_bytes: bytes | None, comment: str) -> None:
    from mutagen.id3 import APIC, TALB, TIT2, TPE1, TXXX

    tags.delall("TIT2")
    tags.delall("TPE1")
    tags.delall("TALB")
    tags.add(TIT2(encoding=3, text=[track.title]))
    tags.add(TPE1(encoding=3, text=[track.artist]))
    if track.album:
        tags.add(TALB(encoding=3, text=[track.album]))
    tags.add(TXXX(encoding=3, desc="source", text=[comment]))
    if cover_bytes:
        tags.delall("APIC")
        tags.add(APIC(encoding=3, mime="image/jpeg", type=3, desc="Cover", data=cover_bytes))


def fetch_cover_bytes(url: str, session=None) -> bytes | None:
    if not url:
        return None
    import requests

    try:
        resp = (session or requests).get(url, timeout=20, headers={"User-Agent": "Mozilla/5.0"})
        if resp.ok and resp.content:
            return resp.content
    except Exception as e:  # noqa: BLE001
        log.debug("cover download failed: %s", e)
    return None


def find_yandex_match(track: DropTrack, api: YandexDownloadApi) -> dict | None:
    from swingmusic.library.lyrics import LyricsTrack, match_yandex_result

    query = f"{track.artist} {track.title}".strip()
    try:
        results = api.search_tracks(query, limit=5)
    except Exception as e:  # noqa: BLE001
        log.debug("yandex search failed: %s", e)
        return None

    return match_yandex_result(
        LyricsTrack(
            trackhash="",
            filepath="",
            artists=track.artist,
            title=track.title,
            duration=track.duration,
        ),
        results,
    )


def write_lrc(path: Path, text: str) -> bool:
    if not text or not text.strip():
        return False
    lrc = path.with_suffix(".lrc")
    if lrc.exists():
        return False
    lrc.write_text(text, encoding="utf-8")
    return True


# ---------------------------------------------------------------------------
# One track
# ---------------------------------------------------------------------------


@dataclass
class Fetcher:
    """
    :param music_dir: target library directory (``MUSIC_DIR``)
    :param yandex: Yandex API (download-info / search / supplement)
    :param downloaders: ``source -> callable(DropTrack, Path)``; defaults to
        the real Yandex / yt-dlp downloaders (tests pass fakes)
    """

    music_dir: str | os.PathLike
    yandex: YandexDownloadApi | None = None
    downloaders: dict[str, Callable[[DropTrack, Path], None]] = field(default_factory=dict)
    tagger: Callable[[Path, DropTrack, bytes | None], bool] | None = None

    def _downloader(self, source: str) -> Callable[[DropTrack, Path], None]:
        if source in self.downloaders:
            return self.downloaders[source]
        if source == "yandex":
            if self.yandex is None:
                raise RuntimeError("YM_TOKEN is not configured")

            def dl(track: DropTrack, dest: Path) -> None:
                download_yandex(track, dest, self.yandex)  # type: ignore[arg-type]

            return dl

        def dl_yt(track: DropTrack, dest: Path) -> None:
            download_ytdlp(track, dest)

        return dl_yt

    def fetch(self, track: DropTrack) -> FetchResult:
        dest = target_path(self.music_dir, track, "mp3")

        try:
            self._downloader(track.source)(track, dest)
        except Exception as e:  # noqa: BLE001 - per-track errors don't kill the job
            log.warning("drop: download failed for %s - %s: %s", track.artist, track.title, e)
            return FetchResult(status="error", reason=str(e)[:300])

        if not dest.exists() or dest.stat().st_size == 0:
            return FetchResult(status="error", reason="empty file")

        result = FetchResult(status="done", path=str(dest))

        # match on Yandex for cover / lyrics when needed
        match = None
        if self.yandex is not None:
            match = find_yandex_match(track, self.yandex)

        cover_bytes = fetch_cover_bytes(track.cover)
        if cover_bytes is None and match is not None:
            from swingmusic.library.yandex import normalize_track

            cover_bytes = fetch_cover_bytes(normalize_track(match)["cover"])

        tagger = self.tagger or write_tags
        try:
            result.tagged = bool(tagger(dest, track, cover_bytes))
        except Exception as e:  # noqa: BLE001
            log.warning("drop: tagging failed for %s: %s", dest, e)
        result.cover = bool(cover_bytes)

        if match is not None and self.yandex is not None:
            try:
                text = self.yandex.supplement_lyrics(match["id"])
            except Exception as e:  # noqa: BLE001
                log.debug("supplement failed: %s", e)
                text = ""
            try:
                result.lyrics = write_lrc(dest, text)
            except OSError as e:
                log.debug("lrc write failed: %s", e)

        return result


__all__ = [
    "FetchResult",
    "Fetcher",
    "download_url_to_file",
    "download_yandex",
    "download_ytdlp",
    "fetch_cover_bytes",
    "safe_name",
    "target_path",
    "write_lrc",
    "write_tags",
]
