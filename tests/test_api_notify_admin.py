"""
SMTP helpers for the admin panel: /api/notify/status (host/sender, never the
password) and /api/notify/test. Mail goes to the local test SMTP server.
"""

import pytest

from tests.helpers.smtp_server import SmtpTestServer

USER_PW = "user-password"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for var in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM",
                "SMTP_SECURITY", "SMTP_TIMEOUT", "SWINGMUSIC_REGISTRATION"):
        monkeypatch.delenv(var, raising=False)


def smtp_env(monkeypatch, port, **extra):
    monkeypatch.setenv("SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("SMTP_PORT", str(port))
    monkeypatch.setenv("SMTP_SECURITY", "none")
    monkeypatch.setenv("SMTP_FROM", "music@example.com")
    for key, value in extra.items():
        monkeypatch.setenv(key, value)


def login(app, username, password):
    c = app.test_client()
    resp = c.post("/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200, resp.get_json()
    return c


@pytest.fixture()
def admin(env, app):
    """The first account (admin) registered with an e-mail, logged in."""
    c = app.test_client()
    resp = c.post("/api/auth/register",
                  json={"email": "root@example.com", "password": "admin-password",
                        "username": "root"})
    assert resp.status_code == 201
    return c


def test_notify_status_shape_without_secrets(admin, monkeypatch):
    assert admin.get("/api/notify/status").get_json() == {
        "configured": False, "host": None, "from": None,
    }

    smtp_env(monkeypatch, 2525, SMTP_USER="bot", SMTP_PASSWORD="s3cr3t-pw")
    resp = admin.get("/api/notify/status")
    data = resp.get_json()
    assert data == {"configured": True, "host": "127.0.0.1", "from": "music@example.com"}
    assert "s3cr3t-pw" not in resp.get_data(as_text=True)


def test_notify_status_with_broken_config(admin, monkeypatch):
    smtp_env(monkeypatch, 2525, SMTP_SECURITY="bogus", SMTP_PASSWORD="s3cr3t-pw")
    resp = admin.get("/api/notify/status")
    data = resp.get_json()
    assert data["configured"] is False and data["host"] is None and data["from"] is None
    assert "SMTP_SECURITY" in data["error"]
    assert "s3cr3t-pw" not in resp.get_data(as_text=True)


def test_notify_test_sends_to_admin(admin, monkeypatch):
    with SmtpTestServer(credentials=("bot", "pw")) as srv:
        smtp_env(monkeypatch, srv.port, SMTP_USER="bot", SMTP_PASSWORD="pw")
        resp = admin.post("/api/notify/test")

    assert resp.status_code == 200
    assert resp.get_json() == {
        "sent": 1, "recipients": ["root@example.com"],
        "host": "127.0.0.1", "from": "music@example.com",
    }
    [msg] = srv.messages
    assert msg["to"] == ["root@example.com"]
    assert msg["auth"] == ("bot", "pw")
    assert "Subject: Swing Music: test e-mail" in msg["data"]


def test_notify_test_without_smtp_is_503(admin):
    resp = admin.post("/api/notify/test")
    assert resp.status_code == 503 and resp.get_json()["error"] == "smtp_not_configured"


def test_notify_test_with_broken_smtp_config_is_503(admin, monkeypatch):
    smtp_env(monkeypatch, 2525, SMTP_SECURITY="bogus")
    assert admin.post("/api/notify/test").status_code == 503


def test_notify_test_smtp_failure_is_502(admin, monkeypatch):
    with SmtpTestServer(credentials=("bot", "pw")) as srv:
        smtp_env(monkeypatch, srv.port, SMTP_USER="bot", SMTP_PASSWORD="wrong")
        resp = admin.post("/api/notify/test")
    assert resp.status_code == 502 and resp.get_json()["error"] == "smtp_error"
    assert srv.messages == []


def test_notify_test_is_admin_only(admin, app, monkeypatch):
    app.test_client().post("/api/auth/register",
                           json={"email": "bob@example.com", "password": USER_PW, "username": "bob"})
    bob = login(app, "bob", USER_PW)
    with SmtpTestServer() as srv:
        smtp_env(monkeypatch, srv.port)
        assert bob.post("/api/notify/test").status_code == 403
    assert srv.messages == []
    assert app.test_client().post("/api/notify/test").status_code == 401


def test_notify_test_admin_without_email(env, client, monkeypatch):
    client.post("/auth/profile/create", json={"username": "old", "password": "old-password"})
    smtp_env(monkeypatch, 2525)
    resp = client.post("/api/notify/test")
    assert resp.status_code == 400 and resp.get_json()["error"] == "no_recipient"
