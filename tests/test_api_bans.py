"""
Account bans: /api/admin/users/<username>/ban|unban, /api/admin/users/bans,
enforcement on both logins and on every token of the banned account,
expiry, audit log and e-mail to the banned user.
"""

import json
import time

import pytest

from tests.helpers.smtp_server import SmtpTestServer

ADMIN_PW = "admin-password"
USER_PW = "user-password"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    from swingmusic.api import account

    for var in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM",
                "SMTP_SECURITY", "SMTP_TIMEOUT", "SWINGMUSIC_REGISTRATION"):
        monkeypatch.delenv(var, raising=False)
    account.throttle.reset()
    yield
    account.throttle.reset()


def smtp_env(monkeypatch, port):
    monkeypatch.setenv("SMTP_HOST", "127.0.0.1")
    monkeypatch.setenv("SMTP_PORT", str(port))
    monkeypatch.setenv("SMTP_SECURITY", "none")
    monkeypatch.setenv("SMTP_FROM", "music@example.com")


def wait_for(predicate, timeout=5.0):
    end = time.time() + timeout
    while time.time() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


@pytest.fixture()
def admin(env, app):
    c = app.test_client()
    resp = c.post("/api/auth/register",
                  json={"email": "root@example.com", "password": ADMIN_PW, "username": "root"})
    assert resp.status_code == 201
    return c


@pytest.fixture()
def bob(admin, app):
    """A regular account registered with an e-mail, logged in (cookie)."""
    c = app.test_client()
    resp = c.post("/api/auth/register",
                  json={"email": "bob@example.com", "password": USER_PW, "username": "bob"})
    assert resp.status_code == 201
    c.tokens = resp.get_json()
    return c


def ban(admin, username="bob", **body):
    return admin.post(f"/api/admin/users/{username}/ban", json=body)


def login_classic(app, username="bob", password=USER_PW):
    return app.test_client().post("/auth/login",
                                  json={"username": username, "password": password})


def login_email(app, email="bob@example.com", password=USER_PW):
    return app.test_client().post("/api/auth/login", json={"email": email, "password": password})


# ----------------------------------------------------------------- logins


def test_banned_user_cannot_log_in_anywhere(admin, bob, app):
    resp = ban(admin, reason="spam in playlists", until="2999-01-01")
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    assert data["banned"] is True and data["until"] == "2999-01-01T00:00:00Z"
    assert data["by"] == "root" and data["reason"] == "spam in playlists"

    for resp in (login_classic(app), login_email(app), login_email(app, "bob")):
        assert resp.status_code == 403
        body = resp.get_json()
        assert body["error"] == "banned"
        assert "spam in playlists" in body["msg"] and "2999-01-01" in body["msg"]
        assert body["until"] == "2999-01-01T00:00:00Z" and body["permanent"] is False
        assert "accesstoken" not in body


def test_ban_without_until_is_permanent(admin, bob, app):
    data = ban(admin, reason="x").get_json()
    assert data["permanent"] is True and data["until"] is None
    body = login_classic(app).get_json()
    assert body["error"] == "banned" and "permanently" in body["msg"]


def test_wrong_password_of_banned_account_does_not_reveal_ban(admin, bob, app):
    ban(admin)
    assert login_classic(app, password="wrong-password").status_code == 401
    resp = login_email(app, password="wrong-password")
    assert resp.status_code == 401 and resp.get_json()["error"] == "invalid_credentials"


# ----------------------------------------------------------------- tokens


def test_existing_tokens_stop_working(admin, bob, app):
    access, refresh = bob.tokens["accesstoken"], bob.tokens["refreshtoken"]
    assert bob.get("/auth/user").status_code == 200

    ban(admin, reason="abuse")

    # cookie session of the web client
    resp = bob.get("/auth/user")
    assert resp.status_code == 403 and resp.get_json()["error"] == "banned"

    anon = app.test_client()
    bearer = {"Authorization": f"Bearer {access}"}
    for path in ("/auth/user", "/api/notify/status", "/api/scan/status"):
        resp = anon.get(path, headers=bearer)
        assert resp.status_code == 403, path
        assert resp.get_json()["error"] == "banned"

    # endpoints with an optional token must not let it through either
    assert anon.get("/auth/users", headers=bearer).status_code == 403

    # nor can a new access token be minted from the refresh token
    resp = anon.post("/auth/refresh", headers={"Authorization": f"Bearer {refresh}"})
    assert resp.status_code == 403 and resp.get_json()["error"] == "banned"


def test_unban_restores_access(admin, bob, app):
    ban(admin)
    resp = admin.post("/api/admin/users/bob/unban")
    assert resp.status_code == 200
    assert resp.get_json() == {"username": "bob", "banned": False, "changed": True}

    assert bob.get("/auth/user").status_code == 200
    assert login_classic(app).status_code == 200
    assert login_email(app).status_code == 200

    # idempotent
    assert admin.post("/api/admin/users/bob/unban").get_json()["changed"] is False


def test_other_users_are_not_affected(admin, bob, app):
    ban(admin)
    assert admin.get("/auth/user").status_code == 200
    assert login_classic(app, "root", ADMIN_PW).status_code == 200


# ----------------------------------------------------------------- expiry


def test_expired_ban_stops_applying_by_itself(admin, bob, app, monkeypatch):
    from swingmusic.db.userdata import UserTable
    from swingmusic.lib import bans

    until = int(time.time()) + 3600
    assert ban(admin, until=until).status_code == 200
    assert login_classic(app).status_code == 403
    assert [b["username"] for b in admin.get("/api/admin/users/bans").get_json()["bans"]] == ["bob"]

    real_now = time.time
    monkeypatch.setattr(bans, "now", lambda: real_now() + 7200)

    # not listed any more, login works, the stale record is cleaned up
    assert admin.get("/api/admin/users/bans").get_json()["bans"] == []
    assert login_classic(app).status_code == 200
    assert "banned" not in bans.normalize_extra(UserTable.get_by_username("bob").extra)
    # the e-mail survived the clean up
    assert bans.user_email(UserTable.get_by_username("bob")) == "bob@example.com"


def test_old_token_works_again_after_expiry(admin, bob, app, monkeypatch):
    from swingmusic.lib import bans

    ban(admin, until=int(time.time()) + 60)
    assert bob.get("/auth/user").status_code == 403
    real_now = time.time
    monkeypatch.setattr(bans, "now", lambda: real_now() + 120)
    assert bob.get("/auth/user").status_code == 200


@pytest.mark.parametrize("until", ["2000-01-01", "yesterday", 1, "2020-05-01T10:00:00+03:00", True])
def test_invalid_or_past_until_is_rejected(admin, bob, until):
    resp = ban(admin, until=until)
    assert resp.status_code in (400, 422)
    if resp.status_code == 400:
        assert resp.get_json()["error"] == "invalid_until"
    assert admin.get("/api/admin/users/bans").get_json()["bans"] == []


def test_parse_until_formats(monkeypatch):
    from swingmusic.lib import bans

    monkeypatch.setattr(bans, "now", lambda: 1_000_000_000)
    assert bans.parse_until(None) is None
    assert bans.parse_until("") is None
    assert bans.parse_until("2030-01-01") == 1893456000
    assert bans.parse_until("2030-01-01T03:00:00+03:00") == 1893456000
    assert bans.parse_until("2030-01-01T00:00:00Z") == 1893456000
    assert bans.parse_until(1893456000) == 1893456000
    assert bans.parse_until("1893456000") == 1893456000
    with pytest.raises(ValueError):
        bans.parse_until("1990-01-01")


# ------------------------------------------------------------------ rules


def test_cannot_ban_yourself(admin):
    resp = ban(admin, "root")
    assert resp.status_code == 400 and resp.get_json()["error"] == "cannot_ban_self"


def test_cannot_ban_last_admin(env):
    from swingmusic.lib import bans
    from types import SimpleNamespace

    with pytest.raises(bans.BanError) as e:
        # e.g. a ban coming from a complaint while the only admin is the target
        bans.ban_user(SimpleNamespace(id=1, username="root", roles=["admin"], extra={}),
                      actor="someone-else")
    assert e.value.error == "last_admin"


def test_cannot_ban_last_admin_via_api(admin, app, env):
    from swingmusic.db.userdata import UserTable

    # a second admin, then the first one gets banned: the remaining admin
    # can't be banned by anybody (here: by a stale admin token of root)
    admin.post("/auth/profile/create", json={"username": "alice", "password": USER_PW})
    alice = UserTable.get_by_username("alice")
    UserTable.update_one({"id": alice.id, "roles": ["admin"]})
    alice_client = app.test_client()
    assert alice_client.post("/auth/login",
                             json={"username": "alice", "password": USER_PW}).status_code == 200

    assert ban(alice_client, "root").status_code == 200
    # root is banned now; alice is the last active admin and cannot ban herself
    resp = ban(alice_client, "alice")
    assert resp.status_code == 400


def test_admin_can_ban_another_admin(admin, app):
    from swingmusic.db.userdata import UserTable

    admin.post("/auth/profile/create", json={"username": "alice", "password": USER_PW})
    alice = UserTable.get_by_username("alice")
    UserTable.update_one({"id": alice.id, "roles": ["admin"]})
    assert ban(admin, "alice").status_code == 200


def test_unknown_user_is_404(admin):
    assert ban(admin, "nobody").status_code == 404
    assert admin.post("/api/admin/users/nobody/unban").status_code == 404


def test_endpoints_are_admin_only(admin, bob, app):
    for method, path in (("post", "/api/admin/users/root/ban"),
                         ("post", "/api/admin/users/root/unban"),
                         ("get", "/api/admin/users/bans"),
                         ("get", "/api/admin/moderation/log")):
        resp = getattr(bob, method)(path, json={})
        assert resp.status_code == 403, path
        resp = getattr(app.test_client(), method)(path, json={})
        assert resp.status_code == 401, path

    assert login_classic(app, "root", ADMIN_PW).status_code == 200


# ------------------------------------------------------------ list / audit


def test_list_bans(admin, bob, app):
    admin.post("/auth/profile/create", json={"username": "carol", "password": USER_PW})
    ban(admin, "bob", reason="r1")
    ban(admin, "carol", reason="r2", until="2999-12-31T23:00:00Z")

    bans = {b["username"]: b for b in admin.get("/api/admin/users/bans").get_json()["bans"]}
    assert set(bans) == {"bob", "carol"}
    assert bans["bob"]["permanent"] and bans["bob"]["reason"] == "r1" and bans["bob"]["by"] == "root"
    assert bans["carol"]["until"] == "2999-12-31T23:00:00Z"
    assert bans["carol"]["at"].endswith("Z")


def test_bans_are_audited(admin, bob):
    ban(admin, reason="spam")
    admin.post("/api/admin/users/bob/unban")

    log = admin.get("/api/admin/moderation/log").get_json()
    assert log["total"] == 2
    unban_entry, ban_entry = log["items"]
    assert (ban_entry["actor"], ban_entry["action"], ban_entry["target_id"]) == ("root", "ban", "bob")
    assert ban_entry["details"]["reason"] == "spam" and ban_entry["at"] > 0
    assert (unban_entry["actor"], unban_entry["action"]) == ("root", "unban")

    page = admin.get("/api/admin/moderation/log?limit=1&offset=1").get_json()
    assert [i["action"] for i in page["items"]] == ["ban"] and page["total"] == 2


# ------------------------------------------------------------------ extra


def test_extra_stored_as_json_string_is_normalised(admin, bob, app):
    """Older rows may keep ``extra`` as a JSON *string*; the ban must not
    lose the e-mail stored there, and the ban must be readable back."""
    from sqlalchemy import text

    from swingmusic.db.engine import DbEngine
    from swingmusic.db.userdata import UserTable
    from swingmusic.lib import bans

    raw = json.dumps(json.dumps({"email": "bob@example.com", "firstname": "Bob"}))
    with DbEngine.manager(commit=True) as conn:
        conn.execute(text("UPDATE user SET extra = :e WHERE username = 'bob'"), {"e": raw})
    assert isinstance(UserTable.get_by_username("bob").extra, str)

    assert login_email(app).status_code == 200  # e-mail found in the string
    assert ban(admin, reason="r").status_code == 200

    extra = bans.normalize_extra(UserTable.get_by_username("bob").extra)
    assert extra["email"] == "bob@example.com" and extra["firstname"] == "Bob"
    assert extra["banned"]["reason"] == "r"
    assert login_email(app).status_code == 403


@pytest.mark.parametrize("value, expected", [
    (None, {}), ("", {}), ("not json", {}), ("[1, 2]", {}), (42, {}),
    ({"a": 1}, {"a": 1}), ('{"a": 1}', {"a": 1}), (json.dumps('{"a": 1}'), {"a": 1}),
])
def test_normalize_extra(value, expected):
    from swingmusic.lib import bans

    assert bans.normalize_extra(value) == expected


# ------------------------------------------------------------------- mail


def test_banned_and_unbanned_user_gets_an_email(admin, bob, monkeypatch):
    with SmtpTestServer() as srv:
        smtp_env(monkeypatch, srv.port)
        assert ban(admin, reason="spam", until="2999-01-01").status_code == 200
        assert wait_for(lambda: len(srv.messages) == 1)
        assert admin.post("/api/admin/users/bob/unban").status_code == 200
        assert wait_for(lambda: len(srv.messages) == 2)

    first, second = srv.messages
    assert first["to"] == ["bob@example.com"]
    assert "banned" in first["data"] and "spam" in first["data"] and "2999-01-01" in first["data"]
    assert second["to"] == ["bob@example.com"] and "unbanned" in second["data"]


def test_mail_failure_does_not_break_ban(admin, bob, monkeypatch):
    from tests.helpers.smtp_server import free_port

    smtp_env(monkeypatch, free_port())  # nothing listens there
    monkeypatch.setenv("SMTP_TIMEOUT", "1")
    assert ban(admin).status_code == 200
    assert admin.get("/api/admin/users/bans").get_json()["bans"][0]["username"] == "bob"
