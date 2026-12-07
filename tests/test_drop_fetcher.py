"""
Dropbox fetcher: target paths, tag/cover/lrc enrichment, per-track failure
isolation. Downloads are injected fakes; nothing hits the network.
"""

import io

import pytest

from swingmusic.library.drop.fetcher import (
    Fetcher,
    safe_name,
    target_path,
    write_lrc,
    write_tags,
)
from swingmusic.library.drop.resolver import DropTrack


def mp3_bytes():
    """A minimal file that mutagen treats as an MP3 with an ID3 tag."""
    from mutagen.id3 import ID3, TIT2

    buffer = io.BytesIO()
    tags = ID3()
    tags.add(TIT2(encoding=3, text=["x"]))
    tags.save(buffer)
    return buffer.getvalue() + b"\xff\xfb\x90\x00" * 64


class FakeYandex:
    def __init__(self, lyrics="line 1\nline 2", results=None):
        self.lyrics = lyrics
        self.searches = []
        self.supplements = []
        self.results = (
            results
            if results is not None
            else [
                {
                    "id": "77",
                    "title": "Song",
                    "artist": "Artist",
                    "duration": 200,
                    "coverUri": "avatars.yandex.net/c/%%",
                }
            ]
        )

    def download_info(self, tid):
        return [{"bitrateInKbps": 320, "downloadInfoUrl": f"https://di/{tid}"}]

    def search_tracks(self, text, limit=5):
        self.searches.append(text)
        return self.results

    def supplement_lyrics(self, tid):
        self.supplements.append(tid)
        return self.lyrics


def yandex_downloader(paths):
    def download(track, dest):
        targets.append(track)
        paths.append(dest)
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(mp3_bytes())

    return download


targets = []


@pytest.fixture(autouse=True)
def _reset():
    targets.clear()


def test_safe_name_and_target_path(tmp_path):
    assert safe_name('AC/DC: "Live"') == "AC_DC_ _Live"
    assert safe_name(" ..Artist. ") == "Artist"
    assert safe_name("") == "Unknown"

    track = DropTrack(artist="Artist", title="Song")
    p1 = target_path(tmp_path, track, "mp3")
    assert p1 == tmp_path / "Artist" / "Song.mp3"
    p1.parent.mkdir()
    p1.write_bytes(b"x")
    p2 = target_path(tmp_path, track, "mp3")
    assert p2.name == "Song (2).mp3"


def test_fetch_writes_audio_tags_and_lrc(tmp_path):
    downloaded = []
    yandex = FakeYandex()
    fetcher = Fetcher(
        music_dir=tmp_path,
        yandex=yandex,
        downloaders={"yandex": yandex_downloader(downloaded)},
    )

    result = fetcher.fetch(DropTrack("Artist", "Song", source="yandex", source_id="1"))

    assert result.status == "done"
    dest = tmp_path / "Artist" / "Song.mp3"
    assert result.path == str(dest)
    assert dest.exists()
    assert result.tagged
    assert (dest.with_suffix(".lrc")).read_text(encoding="utf-8").startswith("line 1")
    assert yandex.supplements == ["77"]

    # tags are readable by the same library the scanner uses
    from tinytag import TinyTag

    tags = TinyTag.get(str(dest))
    assert tags.title == "Song"
    assert tags.artist == "Artist"


def test_download_failure_is_reported_per_track(tmp_path):
    def boom(track, dest):
        raise RuntimeError("yt-dlp exploded")

    fetcher = Fetcher(music_dir=tmp_path, downloaders={"soundcloud": boom})
    result = fetcher.fetch(DropTrack("A", "B", source="soundcloud", url="u"))

    assert result.status == "error"
    assert "yt-dlp exploded" in result.reason


def test_empty_download_is_an_error(tmp_path):
    def empty(track, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(b"")

    fetcher = Fetcher(music_dir=tmp_path, downloaders={"soundcloud": empty})
    assert fetcher.fetch(DropTrack("A", "B", source="soundcloud")).status == "error"


def test_yandex_without_token_fails_cleanly(tmp_path):
    fetcher = Fetcher(music_dir=tmp_path, yandex=None, downloaders={})
    result = fetcher.fetch(DropTrack("A", "B", source="yandex", source_id="1"))
    assert result.status == "error"
    assert "YM_TOKEN" in result.reason


def test_enrichment_failures_do_not_fail_track(tmp_path):
    class BrokenYandex(FakeYandex):
        def search_tracks(self, text, limit=5):
            raise RuntimeError("search down")

    downloaded = []
    fetcher = Fetcher(
        music_dir=tmp_path,
        yandex=BrokenYandex(),
        downloaders={"yandex": yandex_downloader(downloaded)},
        tagger=lambda path, track, cover: False,
    )
    result = fetcher.fetch(DropTrack("Artist", "Song", source="yandex", source_id="1"))
    assert result.status == "done"
    assert result.tagged is False
    assert result.lyrics is False


def test_custom_tagger_receives_cover(tmp_path):
    seen = {}

    def tagger(path, track, cover):
        seen["cover"] = cover
        return True

    downloaded = []
    fetcher = Fetcher(
        music_dir=tmp_path,
        yandex=FakeYandex(results=[]),
        downloaders={"yandex": yandex_downloader(downloaded)},
        tagger=tagger,
    )
    fetcher.fetch(
        DropTrack(
            "Artist",
            "Song",
            source="yandex",
            source_id="1",
            cover="http://localhost/does-not-exist",
        )
    )
    assert seen["cover"] is None


def test_write_lrc_never_overwrites(tmp_path):
    audio = tmp_path / "x.mp3"
    audio.write_bytes(b"x")
    assert write_lrc(audio, "one")
    assert not write_lrc(audio, "two")
    assert audio.with_suffix(".lrc").read_text() == "one"


def test_write_tags_m4a_container(tmp_path):
    audio = tmp_path / "x.m4a"
    audio.write_bytes(b"not really mp4")
    assert write_tags(audio, DropTrack("a", "b")) is False


def test_ytdlp_command_falls_back_to_python_module(monkeypatch):
    """No console script (e.g. installed without scripts): use ``python -m yt_dlp``."""
    import sys
    import types

    from swingmusic.library.drop import fetcher

    monkeypatch.setattr(fetcher.shutil, "which", lambda name: None)
    monkeypatch.setitem(sys.modules, "yt_dlp", types.ModuleType("yt_dlp"))
    cmd = fetcher.ytdlp_command()
    assert cmd is not None
    assert cmd[-2:] == ["-m", "yt_dlp"]
    assert cmd[0] == sys.executable

    monkeypatch.setitem(sys.modules, "yt_dlp", None)  # an unimportable module
    assert fetcher.ytdlp_command() is None


def test_download_ytdlp_reports_missing_ffmpeg(monkeypatch, tmp_path):
    from swingmusic.library.drop import fetcher

    monkeypatch.setattr(fetcher, "ytdlp_command", lambda: ["yt-dlp"])
    monkeypatch.setattr(fetcher.shutil, "which", lambda name: None)

    with pytest.raises(RuntimeError, match="ffmpeg"):
        fetcher.download_ytdlp(
            fetcher.DropTrack("A", "B", source="soundcloud", url="https://soundcloud.com/a/b"),
            tmp_path / "b.mp3",
        )
