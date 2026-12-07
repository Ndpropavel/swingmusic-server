"""
HTTP level: POST /api/drop, GET /api/drop, GET /api/drop/<job_id>.
The queue is replaced by one with fake resolver/fetcher; the default queue's
post-job scan is disabled so the test never triggers a real library scan.
"""

import pytest

from swingmusic.library.drop.queue import DropQueue


class FakeResolver:
    def __init__(self, error=None):
        self.error = error

    def resolve(self, url):
        from swingmusic.library.drop.resolver import DropTrack, ResolveError, ResolvedPlaylist

        if self.error:
            raise ResolveError(self.error)
        return ResolvedPlaylist(
            tracks=[
                DropTrack(artist="Artist", title="One", source="yandex", source_id="1"),
                DropTrack(artist="Artist", title="Two", source="yandex", source_id="2"),
            ]
        )


class FakeFetcher:
    def fetch(self, track):
        from swingmusic.library.drop.fetcher import FetchResult

        return FetchResult(status="done", path=f"/music/{track.title}.mp3")


@pytest.fixture()
def drop_queue(env):
    from swingmusic.library.drop.queue import set_drop_queue

    q = DropQueue(
        resolver_factory=lambda: FakeResolver(),
        fetcher_factory=FakeFetcher,
        deduper_factory=lambda: _Deduper(),
        scan_after_job=False,
    )
    q.start()
    set_drop_queue(q)
    yield q
    q.stop()
    set_drop_queue(None)


def _Deduper():
    from swingmusic.library.drop.dedupe import Deduper

    return Deduper()


def login(client):
    resp = client.post("/auth/profile/create", json={"username": "tester", "password": "secret-pass"})
    assert resp.status_code == 200


def test_post_creates_job(client, drop_queue):
    login(client)
    resp = client.post("/api/drop", json={"url": "https://music.yandex.ru/album/1"})
    assert resp.status_code == 202
    job_id = resp.get_json()["job_id"]

    assert drop_queue.wait_idle(10)

    job = client.get(f"/api/drop/{job_id}").get_json()
    assert job["state"] == "finished"
    assert job["total"] == 2
    assert [t["status"] for t in job["tracks"]] == ["done", "done"]


def test_post_without_url(client, drop_queue):
    login(client)
    assert client.post("/api/drop", json={"url": ""}).status_code == 400


def test_list_jobs(client, drop_queue):
    login(client)
    client.post("/api/drop", json={"url": "https://music.yandex.ru/track/5"})
    drop_queue.wait_idle(10)

    data = client.get("/api/drop").get_json()
    assert len(data["jobs"]) == 1
    assert data["jobs"][0]["url"] == "https://music.yandex.ru/track/5"
    assert "tracks" not in data["jobs"][0]


def test_unknown_job(client, drop_queue):
    login(client)
    resp = client.get("/api/drop/nope")
    assert resp.status_code == 404


def test_resolve_error_is_reported(client, env):
    from swingmusic.library.drop.queue import set_drop_queue

    q = DropQueue(
        resolver_factory=lambda: FakeResolver(error="unsupported link"),
        fetcher_factory=FakeFetcher,
        deduper_factory=_Deduper,
        scan_after_job=False,
    )
    q.start()
    set_drop_queue(q)
    try:
        login(client)
        job_id = client.post("/api/drop", json={"url": "https://example.com"}).get_json()["job_id"]
        q.wait_idle(10)
        job = client.get(f"/api/drop/{job_id}").get_json()
        assert job["state"] == "error"
        assert "unsupported link" in job["error"]
    finally:
        q.stop()
        set_drop_queue(None)


def test_requires_auth(client):
    assert client.get("/api/drop").status_code == 401
