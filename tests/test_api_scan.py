"""
POST /api/scan: end-to-end through Flask -- a song appears in the memory
stores and the DB, the status endpoint reports it, concurrent requests are
rejected with 409.
"""

import json
import time

from tests.helpers.audio import write_mp3_with_id3


def seed_client_config(env):
    path = env.paths.client_path
    path.mkdir(parents=True, exist_ok=True)
    (path / "index.html").write_text("<html></html>")


def wait_for(predicate, timeout=10.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if predicate():
            return True
        time.sleep(0.02)
    return False


def test_scan_endpoint_indexes_new_files(env, client, monkeypatch):
    from swingmusic.library import covers, scanner

    covers.set_online_provider(lambda *a: None)
    write_mp3_with_id3(env.music / "Artist" / "Song.mp3", "Song", "Artist", album="LP")

    _login(client)

    resp = client.post("/api/scan", json={})
    assert resp.status_code == 200
    assert resp.get_json()["status"] in ("started", "running")

    from swingmusic.store.tracks import TrackStore

    assert wait_for(lambda: any(t.title == "Song" for t in TrackStore.get_flat_list()))
    assert wait_for(lambda: scanner.get_scanner_service().state == "idle")

    status = client.get("/api/scan/status").get_json()
    assert status["last"]["added"] >= 1

    from swingmusic.store.albums import AlbumStore

    assert wait_for(lambda: len(AlbumStore.albummap) >= 1)


def _login(client):
    """First request creates the admin and sets the JWT cookie."""
    resp = client.post("/auth/profile/create", json={"username": "tester", "password": "secret-pass"})
    assert resp.status_code == 200


def test_scan_without_body(env, client):
    _login(client)
    resp = client.post("/api/scan")
    assert resp.status_code == 200


def test_scan_already_running_returns_409(env, client):
    from swingmusic.library.scanner import ScannerService, set_scanner_service

    def slow(**kwargs):
        time.sleep(0.3)
        from swingmusic.library.scanner import ScanResult

        return ScanResult()

    service = ScannerService(scan=slow)
    set_scanner_service(service)
    _login(client)
    assert client.post("/api/scan", json={}).status_code == 200
    assert client.post("/api/scan", json={}).status_code == 409
    service.wait(5)
    set_scanner_service(None)


def test_legacy_trigger_scan_still_works(env, client):
    _login(client)
    # the old endpoint keeps working for existing clients
    resp = client.get("/notsettings/trigger-scan")
    assert resp.status_code == 200
    _ = json
