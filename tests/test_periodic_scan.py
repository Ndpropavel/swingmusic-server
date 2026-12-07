"""
Periodic scan worker: interval handling, enable/disable, stop behaviour.
"""

import pytest

from swingmusic import periodic_scan
from swingmusic.library.scanner import ScanResult, set_scanner_service


@pytest.fixture()
def fake_service(env):
    from swingmusic.library.scanner import ScannerService

    calls = []

    def scan(**kwargs):
        calls.append(kwargs)
        return ScanResult()

    service = ScannerService(scan=scan)
    set_scanner_service(service)
    yield calls
    set_scanner_service(None)


def test_interval_defaults_to_ten_minutes(env, monkeypatch):
    monkeypatch.delenv("SWINGMUSIC_SCAN_INTERVAL", raising=False)
    env.config.scanInterval = 10
    assert periodic_scan.scan_interval_seconds() == 600


def test_interval_from_config_and_env(env, monkeypatch):
    env.config.scanInterval = 3
    assert periodic_scan.scan_interval_seconds() == 180

    monkeypatch.setenv("SWINGMUSIC_SCAN_INTERVAL", "5")
    assert periodic_scan.scan_interval_seconds() == 300

    # nonsense or too-small values fall back to the default
    monkeypatch.setenv("SWINGMUSIC_SCAN_INTERVAL", "0")
    assert periodic_scan.scan_interval_seconds() == 600
    monkeypatch.setenv("SWINGMUSIC_SCAN_INTERVAL", "abc")
    assert periodic_scan.scan_interval_seconds() == 600


def test_disabled_by_config(env, fake_service):
    env.config.enablePeriodicScans = False
    sleeps = []

    periodic_scan.run_periodic_scans(iterations=1, sleep=sleeps.append)

    assert fake_service == []
    assert sleeps == []


def test_disabled_by_env(env, fake_service, monkeypatch):
    env.config.enablePeriodicScans = True
    monkeypatch.setenv("SWINGMUSIC_PERIODIC_SCAN", "0")

    periodic_scan.run_periodic_scans(iterations=1, sleep=lambda s: False)

    assert fake_service == []


def test_runs_the_configured_number_of_scans_and_sleeps_between(env, fake_service, monkeypatch):
    env.config.enablePeriodicScans = True
    monkeypatch.setenv("SWINGMUSIC_SCAN_INTERVAL", "2")
    sleeps = []

    periodic_scan.run_periodic_scans(iterations=3, sleep=lambda s: sleeps.append(s) or False)

    assert len(fake_service) == 3
    # no sleep after the last scan
    assert sleeps == [120, 120]
    assert all(call.get("force") is False for call in fake_service)


def test_stop_interrupts_worker(env, fake_service):
    env.config.enablePeriodicScans = True

    # sleep returns True == stop requested
    periodic_scan._stop_event.clear()
    periodic_scan.run_periodic_scans(iterations=None, sleep=lambda s: True)

    assert len(fake_service) == 1
    periodic_scan._stop_event.clear()


def test_scan_errors_do_not_kill_the_worker(env):
    from swingmusic.library.scanner import ScannerService

    state = {"n": 0}

    def flaky(**kwargs):
        state["n"] += 1
        raise RuntimeError("boom")

    env.config.enablePeriodicScans = True
    set_scanner_service(ScannerService(scan=flaky))

    periodic_scan.run_periodic_scans(iterations=3, sleep=lambda s: False)

    assert state["n"] == 3
    set_scanner_service(None)


def test_busy_scanner_is_skipped_not_fatal(env):
    from swingmusic.library.scanner import ScannerService

    started = {"n": 0}

    def scan(**kwargs):
        started["n"] += 1
        return ScanResult()

    env.config.enablePeriodicScans = True
    service = ScannerService(scan=scan)
    set_scanner_service(service)

    # pretend another scan is in flight for the whole run
    service._thread = type("T", (), {"is_alive": lambda _self: True})()
    periodic_scan.run_periodic_scans(iterations=1, sleep=lambda s: False)
    assert started["n"] == 0
    service._thread = None
    set_scanner_service(None)


def test_start_periodic_scans_respects_disabled_config(env):
    env.config.enablePeriodicScans = False
    periodic_scan.stop_periodic_scans(timeout=1)
    assert periodic_scan.start_periodic_scans() is False
