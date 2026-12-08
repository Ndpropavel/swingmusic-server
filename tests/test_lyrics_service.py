"""
Lyrics service: .lrc sidecars, tags, duplicates, Yandex fetch + caching and
graceful not-found behaviour. No network: the Yandex provider is a fake.
"""

import os

import pytest

from swingmusic.library import lyrics as service
from swingmusic.library.lyrics import (
    LyricsCache,
    LyricsTrack,
    get_lyrics,
    match_yandex_result,
    set_cache,
    set_provider_factory,
)

SYNCED_LRC = """[ar:Artist]
[ti:Song]
[00:01.50]First line
[00:12.00]Second line
"""

PLAIN = "Line one\nLine two\n"


class FakeYandex:
    def __init__(self, results=None, lyrics=""):
        self.results = results or []
        self.lyrics = lyrics
        self.search_calls = []
        self.supplement_calls = []

    def search_tracks(self, text, limit=10):
        self.search_calls.append(text)
        return self.results

    def supplement_lyrics(self, track_id):
        self.supplement_calls.append(track_id)
        return self.lyrics


def make_track(path, **kwargs):
    return LyricsTrack(
        trackhash=kwargs.pop("trackhash", "th1"),
        filepath=str(path),
        artists=kwargs.pop("artists", "Artist"),
        title=kwargs.pop("title", "Song"),
        duration=kwargs.pop("duration", 200),
        **kwargs,
    )


@pytest.fixture()
def cache(env):
    c = LyricsCache(env.paths.lyrics_cache_path)
    set_cache(c)
    yield c
    set_cache(None)


@pytest.fixture()
def fake_yandex(env):
    holder = {"api": None}

    def factory():
        return holder["api"]

    set_provider_factory(factory)
    yield holder
    set_provider_factory(None)


def song_file(tmp_path, writable=True):
    folder = tmp_path / ("w" if writable else "ro")
    folder.mkdir()
    path = folder / "song.mp3"
    path.write_bytes(b"id3")
    return path


# ---------------------------------------------------------------- sidecars


def test_synced_lrc_next_to_file(tmp_path, cache, fake_yandex):
    path = song_file(tmp_path)
    path.with_suffix(".lrc").write_text(SYNCED_LRC, encoding="utf-8")
    fake_yandex["api"] = FakeYandex()

    result = get_lyrics(make_track(path))

    assert result.status == "ok"
    assert result.format == "lrc"
    assert result.synced is True
    assert result.source == "file"
    # the inherited parser reads "01.50" as 1.050s (1 s 50 ms), as documented
    # in lib/lyrics.py; the service only converts the result to ms
    assert result.lines[0].time == 1050
    assert result.lines[0].text == "First line"
    assert result.lines[1].time == 12000
    assert result.lines[1].text == "Second line"
    assert fake_yandex["api"].search_calls == []


def test_plain_lrc(tmp_path, cache, fake_yandex):
    path = song_file(tmp_path)
    path.with_suffix(".lrc").write_text(PLAIN, encoding="utf-8")
    fake_yandex["api"] = FakeYandex()

    result = get_lyrics(make_track(path))

    assert result.format == "plain"
    assert result.synced is False
    assert [line.text for line in result.lines] == ["Line one", "Line two"]
    assert all(line.time is None for line in result.lines)


def test_rlrc_is_read_too(tmp_path, cache, fake_yandex):
    path = song_file(tmp_path)
    path.with_suffix(".rlrc").write_text(SYNCED_LRC, encoding="utf-8")
    result = get_lyrics(make_track(path))
    assert result.synced


def test_embedded_lyrics_tag(tmp_path, cache, fake_yandex):
    path = song_file(tmp_path)
    result = get_lyrics(make_track(path, extra={"lyrics": ["From tags"]}))
    assert result.source == "tags"
    assert result.lines[0].text == "From tags"


def test_duplicate_file_sidecar(tmp_path, cache, fake_yandex):
    path = song_file(tmp_path)
    other = tmp_path / "ro2" / "same.mp3"
    other.parent.mkdir()
    other.write_bytes(b"id3")
    other.with_suffix(".lrc").write_text(SYNCED_LRC, encoding="utf-8")

    result = get_lyrics(make_track(path), duplicates=[make_track(other, trackhash="th2")])
    assert result.source == "duplicate"
    assert result.synced


# ---------------------------------------------------------------- yandex


def yandex_result(id_="42", title="Song", artist="Artist", duration=200):
    return {"id": id_, "title": title, "artist": artist, "duration": duration}


def test_yandex_fetch_writes_lrc_when_library_is_writable(tmp_path, cache, fake_yandex):
    path = song_file(tmp_path)
    api = FakeYandex(results=[yandex_result()], lyrics=PLAIN)
    fake_yandex["api"] = api

    result = get_lyrics(make_track(path))

    assert result.status == "ok"
    assert result.source == "yandex"
    assert api.supplement_calls == ["42"]
    assert path.with_suffix(".lrc").read_text(encoding="utf-8").strip() == PLAIN.strip()

    # the next request is served from the file, no new network call
    again = get_lyrics(make_track(path))
    assert again.source == "file"
    assert len(api.search_calls) == 1


def _clear_db(testhash="th1"):
    from swingmusic.db.lyricscache import LyricsCacheTable

    LyricsCacheTable.remove(testhash)


def test_read_only_library_caches_in_database(tmp_path, cache, fake_yandex, db):
    """
    A ``0555`` folder is read-only even for root (the permission bits are
    checked, not only ``os.access``): the fetched lyrics go to the database,
    not next to the track, and are served from there on the next request.
    """
    from swingmusic.db.lyricscache import LyricsCacheTable

    _clear_db()
    path = song_file(tmp_path)
    os.chmod(path.parent, 0o555)
    try:
        api = FakeYandex(results=[yandex_result()], lyrics=PLAIN)
        fake_yandex["api"] = api

        result = get_lyrics(make_track(path))

        assert result.status == "ok"
        assert result.source == "yandex"
        assert not path.with_suffix(".lrc").exists()
        assert env_files(path) == ["song.mp3"]
        assert LyricsCacheTable.get("th1") == PLAIN.strip()
        # the database wins over the config-dir cache
        assert not cache.path_for("th1").is_file()

        cache.clear()
        again = get_lyrics(make_track(path))
        assert again.source == "cache"
        assert [line.text for line in again.lines] == ["Line one", "Line two"]
        assert len(api.search_calls) == 1
    finally:
        os.chmod(path.parent, 0o755)
        _clear_db()


def test_library_is_writable_checks_permission_bits(tmp_path):
    path = song_file(tmp_path)
    assert service.library_is_writable(str(path)) is True

    os.chmod(path.parent, 0o555)
    try:
        assert service.library_is_writable(str(path)) is False
    finally:
        os.chmod(path.parent, 0o755)


def test_writable_library_with_existing_sidecar_reports_file(tmp_path, cache, monkeypatch):
    """
    A sidecar may appear between the read (step 1) and the write: the track is
    then still stored as ``file`` -- never in the database/cache (previously
    ``write_sidecar`` returned None and the lyrics went to the cache).
    """
    from swingmusic.db.lyricscache import LyricsCacheTable

    path = song_file(tmp_path)
    path.with_suffix(".lrc").write_text(PLAIN, encoding="utf-8")

    def refuse(*_args):
        raise AssertionError("write_sidecar must not be called over an existing .lrc")

    monkeypatch.setattr(service, "write_sidecar", refuse)
    assert service.store_fetched(make_track(path), PLAIN) == "file"
    assert not cache.path_for("th1").is_file()
    assert LyricsCacheTable.get("th1") is None
    assert path.with_suffix(".lrc").read_text(encoding="utf-8") == PLAIN


def env_files(path):
    return sorted(p.name for p in path.parent.iterdir())


def test_existing_lrc_is_never_overwritten(tmp_path, cache, fake_yandex):
    """An existing user .lrc wins; the service does not even ask Yandex."""
    path = song_file(tmp_path)
    path.with_suffix(".lrc").write_text(SYNCED_LRC, encoding="utf-8")
    api = FakeYandex(results=[yandex_result()], lyrics=PLAIN)
    fake_yandex["api"] = api

    get_lyrics(make_track(path))
    assert api.search_calls == []
    assert path.with_suffix(".lrc").read_text(encoding="utf-8") == SYNCED_LRC


def test_duration_mismatch_is_rejected(tmp_path, cache, fake_yandex):
    path = song_file(tmp_path)
    api = FakeYandex(results=[yandex_result(duration=400)], lyrics=PLAIN)
    fake_yandex["api"] = api

    result = get_lyrics(make_track(path, duration=200))
    assert result.status == "not_found"
    assert api.supplement_calls == []


def test_title_mismatch_is_rejected(tmp_path, cache, fake_yandex):
    path = song_file(tmp_path)
    fake_yandex["api"] = FakeYandex(results=[yandex_result(title="Other")], lyrics=PLAIN)
    assert get_lyrics(make_track(path)).status == "not_found"


def test_different_version_is_not_matched():
    track = LyricsTrack(trackhash="t", filepath="x", artists="A", title="Song", duration=200)
    results = [
        {"id": "1", "title": "Song (Speed Up)", "artist": "A", "duration": 200},
        {"id": "2", "title": "Song (Remix)", "artist": "A", "duration": 200},
    ]
    assert match_yandex_result(track, results) is None


def test_not_found_is_a_valid_empty_result(tmp_path, cache, fake_yandex):
    path = song_file(tmp_path)
    fake_yandex["api"] = FakeYandex(results=[], lyrics="")

    result = get_lyrics(make_track(path))
    assert result.status == "not_found"
    assert result.lines == []
    assert result.as_dict()["status"] == "not_found"


def test_yandex_is_not_called_without_token_or_provider(tmp_path, cache, monkeypatch):
    monkeypatch.delenv("YM_TOKEN", raising=False)
    set_provider_factory(None)
    path = song_file(tmp_path)
    assert get_lyrics(make_track(path)).status == "not_found"


def test_provider_exception_is_swallowed(tmp_path, cache, fake_yandex):
    path = song_file(tmp_path)

    class Broken:
        def search_tracks(self, text, limit=10):
            raise RuntimeError("timeout")

    fake_yandex["api"] = Broken()
    result = get_lyrics(make_track(path))
    assert result.status == "not_found"


def test_read_only_path_falls_back_to_cache_without_network(
    tmp_path, cache, fake_yandex, monkeypatch
):
    """
    When the folder is not writable ``write_sidecar`` returns None; the bytes
    must end up in the config-dir cache instead.
    """
    path = song_file(tmp_path)
    monkeypatch.setattr(service, "write_sidecar", lambda *a: None)
    fake_yandex["api"] = FakeYandex(results=[yandex_result()], lyrics=PLAIN)

    result = get_lyrics(make_track(path))
    assert result.source == "yandex"
    assert not path.with_suffix(".lrc").exists()
    assert cache.path_for("th1").is_file()
    assert get_lyrics(make_track(path)).source == "cache"


def test_cache_write_failure_is_not_fatal(tmp_path, cache, fake_yandex, monkeypatch):
    path = song_file(tmp_path)
    api = FakeYandex(results=[yandex_result()], lyrics=PLAIN)
    fake_yandex["api"] = api
    monkeypatch.setattr(service, "write_sidecar", lambda *a: None)
    monkeypatch.setattr(cache, "put", lambda *a, **k: False)

    result = get_lyrics(make_track(path))
    assert result.status == "ok"
    assert result.source == "yandex"


def test_synced_lines_have_no_separator_padding():
    """.lrc keeps one space after the time tag; players show the line as-is."""
    from swingmusic.lib.lyrics import Lyrics

    lyrics = Lyrics("[00:01.00]  Эй, братик\n[00:03.00] Паром изо рта красить темноту\n")
    lines = lyrics.format_synced_lyrics()
    assert [line["text"] for line in lines] == ["Эй, братик", "Паром изо рта красить темноту"]
    assert [line["time"] for line in lines] == [1000, 3000]
