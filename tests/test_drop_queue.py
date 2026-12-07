"""
Dropbox queue: job lifecycle, per-track status, dedupe against the library and
inside a job, error isolation, history persistence. Resolver/fetcher fakes --
no network, no yt-dlp.
"""

import json
import time

import pytest

from swingmusic.library.drop.fetcher import FetchResult
from swingmusic.library.drop.queue import (
    STATE_DOWNLOADING,
    STATE_ERROR,
    STATE_FINISHED,
    DropQueue,
    Job,
)
from swingmusic.library.drop.dedupe import track_key
from swingmusic.library.drop.resolver import DropTrack, ResolveError, ResolvedPlaylist


def track(artist, title, source="yandex", sid="1"):
    return DropTrack(artist=artist, title=title, source=source, source_id=sid)


class FakeResolver:
    def __init__(self, tracks=None, error=None, delay=0.0):
        self.tracks = tracks or []
        self.error = error
        self.delay = delay
        self.urls = []

    def resolve(self, url):
        self.urls.append(url)
        if self.delay:
            time.sleep(self.delay)
        if self.error:
            raise ResolveError(self.error)
        return ResolvedPlaylist(tracks=self.tracks)


class FakeFetcher:
    def __init__(self, fail_titles=(), skip_titles=()):
        self.fail_titles = set(fail_titles)
        self.skip_titles = set(skip_titles)
        self.fetched = []

    def fetch(self, t):
        self.fetched.append(t.title)
        if t.title in self.fail_titles:
            raise RuntimeError("network exploded")
        if t.title in self.skip_titles:
            return FetchResult(status="skip", reason="file exists")
        return FetchResult(status="done", path=f"/music/{t.title}.mp3", cover=True, lyrics=True)


class FakeDeduper:
    def __init__(self, library_keys=()):
        from swingmusic.library.drop.dedupe import Deduper

        self._inner = Deduper(library_keys=library_keys)

    def check(self, artist, title):
        return self._inner.check(artist, title)

    def add(self, artist, title):
        self._inner.add(artist, title)


def make_queue(resolver=None, fetcher=None, library_keys=(), history_path=None, **kwargs):
    return DropQueue(
        resolver_factory=lambda: resolver or FakeResolver(),
        fetcher_factory=lambda: fetcher or FakeFetcher(),
        deduper_factory=lambda: FakeDeduper(library_keys),
        history_path=history_path,
        **kwargs,
    )


def test_job_runs_to_completion():

    tracks = [track("A", "One"), track("A", "Two"), track("A", "One")]
    q = make_queue(FakeResolver(tracks), FakeFetcher(), library_keys={track_key("B", "Old")})
    job = q.submit("https://music.yandex.ru/album/1")
    assert q.wait_idle(10)

    data = q.get(job.id).as_dict()
    assert data["state"] == STATE_FINISHED
    assert data["total"] == 3
    assert data["done"] == 3
    statuses = [t["status"] for t in data["tracks"]]
    assert statuses == ["done", "done", "skip"]
    assert data["tracks"][2]["reason"] == "duplicate in this job"
    assert data["tracks"][0]["detail"] == ["cover", "lyrics"]
    q.stop()


def test_library_dedupe_skips():

    fetcher = FakeFetcher()
    q = make_queue(
        FakeResolver([track("A", "Known"), track("A", "New")]),
        fetcher,
        library_keys={track_key("A", "Known (feat. Z)")},
    )
    job = q.submit("https://soundcloud.com/x/sets/y")
    q.wait_idle(10)
    data = q.get(job.id).as_dict()

    assert [t["status"] for t in data["tracks"]] == ["skip", "done"]
    assert data["tracks"][0]["reason"] == "already in library"
    assert fetcher.fetched == ["New"]
    q.stop()


def test_one_failing_track_does_not_abort_job():
    fetcher = FakeFetcher(fail_titles={"Bad"})
    q = make_queue(
        FakeResolver([track("A", "Good"), track("A", "Bad"), track("A", "Skip")]), fetcher
    )
    job = q.submit("url")
    q.wait_idle(10)
    data = q.get(job.id).as_dict()

    assert data["state"] == STATE_FINISHED
    assert [t["status"] for t in data["tracks"]] == ["done", "error", "done"]
    assert "network exploded" in data["tracks"][1]["reason"]
    q.stop()


def test_resolve_error_marks_job_error():
    q = make_queue(FakeResolver(error="unsupported link"))
    job = q.submit("http://example.com")
    q.wait_idle(10)
    data = q.get(job.id).as_dict()
    assert data["state"] == STATE_ERROR
    assert "unsupported link" in data["error"]
    q.stop()


def test_empty_link_rejected():
    q = make_queue()
    with pytest.raises(ValueError):
        q.submit("   ")
    q.stop()


def test_job_is_visible_while_running():
    q = DropQueue(
        resolver_factory=lambda: FakeResolver([track("A", "x")], delay=0.3),
        fetcher_factory=FakeFetcher,
        deduper_factory=FakeDeduper,
    )
    job = q.submit("url")
    time.sleep(0.1)
    data = q.get(job.id).as_dict()
    assert data["state"] in ("resolving", STATE_DOWNLOADING)
    assert q.wait_idle(10)
    q.stop()


def test_history_is_saved_and_reloaded(tmp_path):
    history = tmp_path / "drop" / "jobs.json"
    tracks = [track("A", "One")]
    q = make_queue(FakeResolver(tracks), FakeFetcher(), history_path=history)
    job = q.submit("https://music.yandex.ru/track/1")
    q.wait_idle(10)
    deadline = time.time() + 5
    while not history.exists() and time.time() < deadline:
        time.sleep(0.02)
    q.stop()

    raw = json.loads(history.read_text())
    assert raw["jobs"][0]["id"] == job.id
    assert "tracks" not in raw["jobs"][0]  # only a summary on disk

    # reload as a *new* process would: the finished state is restored
    fresh = DropQueue(history_path=history, autostart=False)
    loaded = fresh.get(job.id)
    assert loaded is not None and loaded.state == STATE_FINISHED
    # ...while the same instance keeps the job it just finished
    assert q.get(job.id).state == STATE_FINISHED


def test_interrupted_jobs_become_errors_on_reload(tmp_path):
    history = tmp_path / "jobs.json"
    history.write_text(
        json.dumps({"jobs": [{"id": "abc", "url": "u", "state": "downloading", "created_at": 1}]})
    )
    q = make_queue(history_path=history)
    job = q.get("abc")
    assert job.state == STATE_ERROR
    assert "interrupted" in job.error
    q.stop()


def test_malformed_history_never_raises(tmp_path):
    """
    Regression: an empty / truncated / non-dict history file (e.g. a crash
    mid-write on an old version) used to raise JSONDecodeError at startup and
    take the whole dropbox queue down with it.
    """
    for content in ("", "{", "null", "[]", '"x"', "{\"jobs\": 5}", "{\"jobs\": [1, {}, {\"id\": \"ok\", \"state\": \"finished\"}]}"):
        history = tmp_path / f"jobs{abs(hash(content))}.json"
        history.write_text(content)
        q = DropQueue(history_path=history, autostart=False)
        assert q.recent() is not None
        q.stop()
    # binary garbage too
    history = tmp_path / "binary.json"
    history.write_bytes(b"\xff\xfe\x00garbage")
    q = DropQueue(history_path=history, autostart=False)
    assert q.recent() is not None
    q.stop()


def test_valid_entries_survive_a_malformed_neighbour(tmp_path):
    history = tmp_path / "jobs.json"
    history.write_text(
        json.dumps(
            {
                "jobs": [
                    {"id": "bad", "url": "u", "state": "finished", "total": "x"},
                    "not-a-dict",
                    {"id": "good", "url": "u", "state": "finished", "total": 2, "done": 2},
                ]
            }
        )
    )
    q = DropQueue(history_path=history, autostart=False)
    assert q.get("bad") is None
    good = q.get("good")
    assert good is not None and good.state == STATE_FINISHED and good.total == 2
    q.stop()


def test_recent_lists_newest_first(tmp_path):
    q = make_queue(FakeResolver([]))
    a = Job(id="a", url="1", created_at=10)
    b = Job(id="b", url="2", created_at=20)
    q.jobs = {"a": a, "b": b}
    assert [j["id"] for j in q.recent()] == ["b", "a"]
    q.stop()


# ---------------------------------------------------------------------------
# End to end with the real Fetcher: files, tags, cover and .lrc on disk.
# Downloaders / Yandex are local fakes; no network (the cover is a file:// url).
# ---------------------------------------------------------------------------


class LocalYandex:
    """Search + supplement (no cover): the cover comes with the track."""

    def __init__(self):
        self.supplements = []

    def search_tracks(self, text, limit=5):
        # the real Yandex shape (see yandex.normalize_track): "<artist> <title>"
        artist, _, title = text.partition(" ")
        return [
            {
                "id": "77",
                "title": title,
                "artists": [{"name": artist}],
                "durationMs": 60000,
            }
        ]

    def supplement_lyrics(self, track_id):
        self.supplements.append(track_id)
        return "drop line 1\ndrop line 2"

    def download_info(self, track_id):
        return [{"codec": "mp3", "bitrate": 320, "downloadInfoUrl": ""}]


def test_download_job_writes_tagged_files_with_cover_and_lrc(tmp_path):
    from helpers.audio import jpeg_bytes, write_mp3_with_id3

    from swingmusic.library.drop.fetcher import Fetcher

    src = tmp_path / "src"
    cover = src / "cover.jpg"
    audio = src / "audio.mp3"
    write_mp3_with_id3(audio, "x", "y")
    cover.parent.mkdir(parents=True, exist_ok=True)
    cover.write_bytes(jpeg_bytes((1, 2, 3)))
    music = tmp_path / "music"

    yandex = LocalYandex()

    # the fetcher downloads ``track.cover`` over HTTP: a loopback stub server
    # answers that one request, so the test never touches the network
    import http.server
    import threading

    class CoverHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):  # noqa: N802
            body = cover.read_bytes()
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    httpd = http.server.ThreadingHTTPServer(("127.0.0.1", 0), CoverHandler)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    cover_url = f"http://127.0.0.1:{httpd.server_address[1]}/cover.jpg"

    def fake_ytdlp(t, dest):
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_bytes(audio.read_bytes())

    fetcher = Fetcher(music_dir=music, yandex=yandex, downloaders={"soundcloud": fake_ytdlp})
    q = DropQueue(
        resolver_factory=lambda: FakeResolver(
            [DropTrack("Artist", "Song", source="soundcloud", cover=cover_url)]
        ),
        fetcher_factory=lambda: fetcher,
        deduper_factory=lambda: FakeDeduper(),
        autostart=True,
        scan_after_job=False,
    )
    try:
        job = q.submit("https://soundcloud.com/artist/song")
        assert q.wait_idle(10)

        data = q.get(job.id).as_dict()
        assert data["state"] == STATE_FINISHED
        assert data["tracks"][0]["status"] == "done"
        assert set(data["tracks"][0]["detail"]) >= {"cover", "lyrics"}

        dest = music / "Artist" / "Song.mp3"
        assert dest.is_file()
        assert dest.with_suffix(".lrc").read_text(encoding="utf-8").startswith("drop line 1")

        from tinytag import TinyTag

        tags = TinyTag.get(str(dest), image=True)
        assert (tags.title, tags.artist) == ("Song", "Artist")
        assert tags.get_image() == cover.read_bytes()
    finally:
        q.stop()
        httpd.shutdown()
