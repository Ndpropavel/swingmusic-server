"""
/api/auth/register, /api/auth/login and /api/notify end-to-end through Flask
(notifications go to a local SMTP test server).
"""

import pytest

from tests.helpers.smtp_server import SmtpTestServer


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    from swingmusic.api import account

    for var in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM",
                "SMTP_SECURITY", "SWINGMUSIC_REGISTRATION"):
        monkeypatch.delenv(var, raising=False)
    account.throttle.reset()
    yield
    account.throttle.reset()


def smtp_env(monkeypatch, port):
    monkeypatch.setenv("SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("SMTP_PORT", str(port))
    monkeypatch.setenv("SMTP_SECURITY", "none")
    monkeypatch.setenv("SMTP_FROM", "music@example.com")


def register(client, email="Admin@Example.com", password="correct horse", **kw):
    return client.post("/api/auth/register", json={"email": email, "password": password, **kw})


def test_first_registration_becomes_admin_and_is_logged_in(env, client):
    resp = register(client)
    assert resp.status_code == 201
    data = resp.get_json()
    assert data["accesstoken"] and data["refreshtoken"]
    assert data["user"]["username"] == "admin"
    assert data["user"]["roles"] == ["admin"]
    assert data["user"]["extra"]["email"] == "admin@example.com"
    assert "password" not in data["user"]
    assert "access_token_cookie" in resp.headers.get("Set-Cookie", "")

    from swingmusic.store.general import GeneralStore

    assert GeneralStore.admin_exists

    # the cookie set by register authenticates further requests
    me = client.get("/auth/user")
    assert me.status_code == 200 and me.get_json()["username"] == "admin"


def test_second_registration_is_a_regular_user(env, client, app):
    assert register(client).status_code == 201

    other = app.test_client()
    resp = register(other, email="bob@example.com", username="bob")
    assert resp.status_code == 201
    assert resp.get_json()["user"]["roles"] == []
    assert resp.get_json()["user"]["username"] == "bob"


def test_bearer_token_from_register_works(env, app):
    token = register(app.test_client()).get_json()["accesstoken"]
    resp = app.test_client().get("/auth/user", headers={"Authorization": f"Bearer {token}"})
    assert resp.status_code == 200


@pytest.mark.parametrize(
    "payload,status,error",
    [
        ({"email": "nope", "password": "longenough"}, 400, "invalid_email"),
        ({"email": "a@b.co", "password": "short"}, 400, "weak_password"),
        ({"email": "a@b.co", "password": "longenough", "username": "Guest"}, 400, "username_reserved"),
    ],
)
def test_register_validation(env, client, payload, status, error):
    resp = client.post("/api/auth/register", json=payload)
    assert resp.status_code == status
    assert resp.get_json()["error"] == error


def test_register_missing_fields_is_422(env, client):
    assert client.post("/api/auth/register", json={"email": "a@b.co"}).status_code == 422


def test_duplicate_email_and_username(env, client, app):
    register(client)
    dup = register(app.test_client(), email=" ADMIN@example.com ")
    assert dup.status_code == 409 and dup.get_json()["error"] == "email_taken"

    taken = register(app.test_client(), email="x@example.com", username="admin")
    assert taken.status_code == 409 and taken.get_json()["error"] == "username_taken"

    # derived usernames are made unique instead of failing
    auto = register(app.test_client(), email="admin@other.org")
    assert auto.status_code == 201
    assert auto.get_json()["user"]["username"] == "admin2"


def test_registration_can_be_closed(env, client, app, monkeypatch):
    monkeypatch.setenv("SWINGMUSIC_REGISTRATION", "closed")
    # the first account (admin) can always be created
    assert register(client).status_code == 201
    resp = register(app.test_client(), email="late@example.com")
    assert resp.status_code == 403
    assert resp.get_json()["error"] == "registration_closed"


def test_login_by_email_and_username(env, client, app):
    register(client, username="boss")

    c = app.test_client()
    ok = c.post("/api/auth/login", json={"email": "ADMIN@example.com", "password": "correct horse"})
    assert ok.status_code == 200
    assert ok.get_json()["user"]["username"] == "boss"
    assert c.get("/auth/user").status_code == 200

    by_name = app.test_client().post("/api/auth/login", json={"email": "boss", "password": "correct horse"})
    assert by_name.status_code == 200

    # the legacy username endpoint keeps working for e-mail accounts
    legacy = app.test_client().post("/auth/login", json={"username": "boss", "password": "correct horse"})
    assert legacy.status_code == 200


def test_login_failures_are_uniform(env, client, app):
    register(client)
    wrong = app.test_client().post("/api/auth/login", json={"email": "admin@example.com", "password": "bad"})
    unknown = app.test_client().post("/api/auth/login", json={"email": "who@example.com", "password": "bad"})
    assert wrong.status_code == unknown.status_code == 401
    assert wrong.get_json() == unknown.get_json()


def test_login_is_throttled_after_repeated_failures(env, client, app):
    from swingmusic.api import account

    register(client)
    c = app.test_client()
    for _ in range(account.throttle.limit):
        assert c.post("/api/auth/login", json={"email": "admin@example.com", "password": "x"}).status_code == 401

    blocked = c.post("/api/auth/login", json={"email": "admin@example.com", "password": "correct horse"})
    assert blocked.status_code == 429
    assert int(blocked.headers["Retry-After"]) > 0


def test_protected_routes_still_need_a_token(env, client):
    register(client)
    anon = client.application.test_client()
    assert anon.post("/api/notify", json={"subject": "s", "message": "m"}).status_code == 401
    assert anon.get("/api/notify/status").status_code == 401


def test_notify_status(env, client, monkeypatch):
    register(client)
    # "configured" stays for old clients; host/from were added for the admin panel
    assert client.get("/api/notify/status").get_json()["configured"] is False
    smtp_env(monkeypatch, 2525)
    assert client.get("/api/notify/status").get_json()["configured"] is True


def test_notify_without_smtp_is_503(env, client):
    register(client)
    resp = client.post("/api/notify", json={"subject": "s", "message": "m"})
    assert resp.status_code == 503
    assert resp.get_json()["error"] == "smtp_not_configured"


def test_notify_sends_to_own_address(env, client, monkeypatch):
    register(client)
    with SmtpTestServer() as srv:
        smtp_env(monkeypatch, srv.port)
        resp = client.post("/api/notify", json={"subject": "Scan done", "message": "42 new tracks"})

    assert resp.status_code == 200
    assert resp.get_json() == {"sent": 1, "recipients": ["admin@example.com"]}
    [msg] = srv.messages
    assert msg["to"] == ["admin@example.com"]
    assert "Subject: Scan done" in msg["data"] and "42 new tracks" in msg["data"]


def test_admin_may_notify_others_user_may_not(env, client, app, monkeypatch):
    register(client)
    user = app.test_client()
    register(user, email="bob@example.com")

    with SmtpTestServer() as srv:
        smtp_env(monkeypatch, srv.port)
        ok = client.post("/api/notify", json={"subject": "s", "message": "m", "to": ["bob@example.com"]})
        denied = user.post("/api/notify", json={"subject": "s", "message": "m", "to": ["admin@example.com"]})
        own = user.post("/api/notify", json={"subject": "s", "message": "m", "to": ["BOB@example.com"]})

    assert ok.status_code == 200
    assert denied.status_code == 403
    assert own.status_code == 200
    assert [m["to"] for m in srv.messages] == [["bob@example.com"], ["bob@example.com"]]


def test_notify_validation(env, client, monkeypatch):
    register(client)
    smtp_env(monkeypatch, 2525)
    bad = client.post("/api/notify", json={"subject": "s", "message": "m", "to": ["nope"]})
    assert bad.status_code == 400 and bad.get_json()["error"] == "invalid_email"
    empty = client.post("/api/notify", json={"subject": "  ", "message": "m"})
    assert empty.status_code == 400


def test_notify_for_account_without_email(env, client, monkeypatch):
    # accounts created the old way (username only) have no e-mail
    client.post("/auth/profile/create", json={"username": "old", "password": "old-secret"})
    smtp_env(monkeypatch, 2525)
    resp = client.post("/api/notify", json={"subject": "s", "message": "m"})
    assert resp.status_code == 400 and resp.get_json()["error"] == "no_recipient"


def test_smtp_failure_is_502(env, client, monkeypatch):
    register(client)
    with SmtpTestServer(credentials=("bot", "pw")) as srv:
        smtp_env(monkeypatch, srv.port)
        monkeypatch.setenv("SMTP_USER", "bot")
        monkeypatch.setenv("SMTP_PASSWORD", "wrong")
        resp = client.post("/api/notify", json={"subject": "s", "message": "m"})
    assert resp.status_code == 502 and resp.get_json()["error"] == "smtp_error"


def test_welcome_mail_on_register(env, client, monkeypatch):
    import time

    with SmtpTestServer() as srv:
        smtp_env(monkeypatch, srv.port)
        assert register(client).status_code == 201
        deadline = time.time() + 5
        while not srv.messages and time.time() < deadline:
            time.sleep(0.02)

    [msg] = srv.messages
    assert msg["to"] == ["admin@example.com"]
    assert "Welcome to Swing Music" in msg["data"]
