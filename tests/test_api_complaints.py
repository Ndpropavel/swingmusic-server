"""
Complaints and ban appeals: POST /api/complaints, GET /api/complaints/mine,
POST /api/complaints/appeal (no token), GET /api/admin/complaints,
POST /api/admin/complaints/<id>/resolve.
"""

import time

import pytest

from tests.helpers.smtp_server import SmtpTestServer

ADMIN_PW = "admin-password"
USER_PW = "user-password"
TRACKHASH = "abcdef0123"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    from swingmusic.api import account, moderation

    for var in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM",
                "SMTP_SECURITY", "SMTP_TIMEOUT", "SWINGMUSIC_REGISTRATION"):
        monkeypatch.delenv(var, raising=False)
    account.throttle.reset()
    moderation.appeal_throttle.reset()
    yield
    account.throttle.reset()
    moderation.appeal_throttle.reset()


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


def register(app, username, email=None, password=USER_PW):
    c = app.test_client()
    resp = c.post("/api/auth/register",
                  json={"email": email or f"{username}@example.com",
                        "password": password, "username": username})
    assert resp.status_code == 201, resp.get_json()
    return c


@pytest.fixture()
def admin(env, app):
    return register(app, "root", password=ADMIN_PW)


@pytest.fixture()
def alice(admin, app):
    return register(app, "alice")


@pytest.fixture()
def bob(admin, app):
    return register(app, "bob")


@pytest.fixture()
def track(env):
    from swingmusic.db.engine import DbEngine
    from swingmusic.db.libdata import TrackTable

    with DbEngine.manager(commit=True) as conn:
        conn.execute(TrackTable.__table__.insert().values(
            album="A", albumartists="X", albumhash="ah", artists="X", bitrate=320,
            copyright=None, date=2020, disc=1, duration=100, filepath="/music/a.mp3",
            folder="/music", genres=None, last_mod=0, title="Song", track=1,
            trackhash=TRACKHASH, extra={},
        ))
    return TRACKHASH


def report(client, target_type="user", target_id="bob", reason="spam", **extra):
    return client.post("/api/complaints", json={"target_type": target_type,
                                                "target_id": target_id,
                                                "reason": reason, **extra})


def resolve(admin, complaint_id, action, **body):
    return admin.post(f"/api/admin/complaints/{complaint_id}/resolve",
                      json={"action": action, **body})


def appeal(app, reason="it was not me", **who):
    return app.test_client().post("/api/complaints/appeal", json={"reason": reason, **who})


# ------------------------------------------------------------ user: create


def test_report_user(alice, bob):
    resp = report(alice, details="spams links")
    assert resp.status_code == 201
    c = resp.get_json()
    assert (c["target_type"], c["target_id"], c["reason"], c["status"]) == ("user", "bob", "spam", "open")
    assert c["details"] == "spams links" and c["created_at"] > 0 and c["resolution"] is None


def test_report_track(alice, track):
    resp = report(alice, "track", track, "copyright")
    assert resp.status_code == 201 and resp.get_json()["target_id"] == track


def test_report_unknown_targets_is_404(alice, env):
    assert report(alice, "user", "nobody").status_code == 404
    resp = report(alice, "track", "doesnotexist")
    assert resp.status_code == 404 and resp.get_json()["error"] == "target_not_found"
    assert report(alice, "playlist", "999").status_code == 404


@pytest.mark.parametrize("body, error", [
    ({"target_type": "album", "target_id": "x", "reason": "spam"}, "invalid_target_type"),
    ({"target_type": "user", "target_id": "bob", "reason": "dislike"}, "invalid_reason"),
    ({"target_type": "user", "target_id": "  ", "reason": "spam"}, "invalid_request"),
    ({"target_type": "user", "target_id": "alice", "reason": "spam"}, "cannot_report_self"),
])
def test_report_validation(alice, bob, body, error):
    resp = alice.post("/api/complaints", json=body)
    assert resp.status_code == 400 and resp.get_json()["error"] == error


def test_report_requires_login(app, env):
    assert report(app.test_client()).status_code == 401
    assert app.test_client().get("/api/complaints/mine").status_code == 401


def test_dedup_one_open_complaint_per_target(alice, bob, admin, track):
    first = report(alice).get_json()
    resp = report(alice, reason="abuse")
    assert resp.status_code == 409
    assert resp.get_json()["error"] == "duplicate" and resp.get_json()["complaint"]["id"] == first["id"]

    # another target, or another reporter: fine
    assert report(alice, "track", track).status_code == 201
    assert report(admin).status_code == 201

    # once closed, a new complaint may be filed
    assert resolve(admin, first["id"], "reject").status_code == 200
    assert report(alice).status_code == 201


def test_my_complaints(alice, bob, admin, track):
    report(alice)
    report(alice, "track", track)
    report(admin)  # not alice's

    data = alice.get("/api/complaints/mine").get_json()
    assert data["total"] == 2
    assert [c["target_type"] for c in data["items"]] == ["track", "user"]  # newest first

    page = alice.get("/api/complaints/mine?limit=1&offset=1").get_json()
    assert [c["target_type"] for c in page["items"]] == ["user"]


# ------------------------------------------------------------------- admin


def test_admin_list_with_status_filter_and_pagination(alice, bob, admin, track):
    ids = [report(alice).get_json()["id"],
           report(alice, "track", track).get_json()["id"],
           report(bob, "user", "alice").get_json()["id"]]
    resolve(admin, ids[0], "dismiss")

    data = admin.get("/api/admin/complaints?status=open").get_json()
    assert data["total"] == 2 and [c["id"] for c in data["items"]] == [ids[2], ids[1]]
    assert data["items"][0]["reporter"] == "bob"

    page = admin.get("/api/admin/complaints?status=open&limit=1&offset=1").get_json()
    assert [c["id"] for c in page["items"]] == [ids[1]] and page["total"] == 2

    assert admin.get("/api/admin/complaints").get_json()["total"] == 3
    assert [c["id"] for c in admin.get("/api/admin/complaints?status=resolved").get_json()["items"]] == [ids[0]]
    resp = admin.get("/api/admin/complaints?status=bogus")
    assert resp.status_code == 400 and resp.get_json()["error"] == "invalid_status"


def test_admin_endpoints_are_admin_only(alice, bob):
    cid = report(alice).get_json()["id"]
    assert alice.get("/api/admin/complaints").status_code == 403
    assert resolve(alice, cid, "dismiss").status_code == 403
    assert resolve(bob, cid, "ban").status_code == 403


def test_resolve_ban_bans_the_reported_user(alice, bob, admin, app):
    cid = report(alice, details="links everywhere").get_json()["id"]
    resp = resolve(admin, cid, "ban", note="spam is not allowed", ban_until="2999-01-01")
    assert resp.status_code == 200, resp.get_json()
    data = resp.get_json()
    c = data["complaint"]
    assert (c["status"], c["action"], c["resolved_by"]) == ("resolved", "ban", "root")
    assert c["resolution"] == "spam is not allowed"
    assert data["ban"]["until"] == "2999-01-01T00:00:00Z"

    # bob is out
    assert bob.get("/auth/user").get_json()["error"] == "banned"
    resp = app.test_client().post("/auth/login", json={"username": "bob", "password": USER_PW})
    assert resp.status_code == 403 and "spam is not allowed" in resp.get_json()["msg"]

    # alice sees the outcome
    mine = alice.get("/api/complaints/mine").get_json()["items"][0]
    assert mine["status"] == "resolved" and mine["resolution"] == "spam is not allowed"

    # audit trail: the ban and the decision
    actions = [i["action"] for i in admin.get("/api/admin/moderation/log").get_json()["items"]]
    assert actions == ["complaint_ban", "ban"]


def test_resolve_ban_without_note_uses_complaint_reason(alice, bob, admin):
    cid = report(alice).get_json()["id"]
    data = resolve(admin, cid, "ban").get_json()
    assert data["ban"]["permanent"] is True and f"complaint #{cid}" in data["ban"]["reason"]


def test_resolve_ban_respects_ban_rules(alice, admin):
    cid = report(alice, "user", "root").get_json()["id"]
    resp = resolve(admin, cid, "ban")  # the admin would ban himself
    assert resp.status_code == 400 and resp.get_json()["error"] == "cannot_ban_self"
    # the complaint stays open
    assert admin.get("/api/admin/complaints?status=open").get_json()["total"] == 1


def test_resolve_ban_is_only_for_users(alice, admin, track):
    cid = report(alice, "track", track).get_json()["id"]
    resp = resolve(admin, cid, "ban")
    assert resp.status_code == 400 and resp.get_json()["error"] == "ban_not_applicable"
    assert resolve(admin, cid, "reject", note="not a copyright issue").status_code == 200


def test_resolve_reject_and_dismiss(alice, bob, admin, app):
    c1 = report(alice).get_json()["id"]
    c2 = report(admin, "user", "alice").get_json()["id"]

    r1 = resolve(admin, c1, "reject", note="no evidence").get_json()["complaint"]
    assert (r1["status"], r1["action"], r1["resolution"]) == ("rejected", "reject", "no evidence")
    r2 = resolve(admin, c2, "dismiss").get_json()["complaint"]
    assert (r2["status"], r2["action"], r2["resolution"]) == ("resolved", "dismiss",
                                                             "Closed without action")
    # nobody was banned
    assert bob.get("/auth/user").status_code == 200


def test_resolve_errors(alice, bob, admin):
    cid = report(alice).get_json()["id"]
    assert resolve(admin, 999, "reject").status_code == 404

    resp = resolve(admin, cid, "unban")  # not an appeal
    assert resp.status_code == 400 and resp.get_json()["error"] == "invalid_action"
    resp = resolve(admin, cid, "ban", ban_until="1999-01-01")
    assert resp.status_code == 400 and resp.get_json()["error"] == "invalid_until"

    assert resolve(admin, cid, "reject").status_code == 200
    resp = resolve(admin, cid, "dismiss")
    assert resp.status_code == 409 and resp.get_json()["error"] == "already_closed"


# ------------------------------------------------------------------ appeal


def ban(admin, username="bob", **body):
    resp = admin.post(f"/api/admin/users/{username}/ban", json=body)
    assert resp.status_code == 200
    return resp


def test_appeal_and_unban(bob, admin, app):
    ban(admin, reason="spam")

    resp = appeal(app, username="bob", reason="I was hacked")
    assert resp.status_code == 202

    appeals = admin.get("/api/admin/complaints?status=appeal").get_json()
    assert appeals["total"] == 1
    a = appeals["items"][0]
    assert (a["target_type"], a["target_id"], a["reporter"], a["status"]) == ("user", "bob", "bob", "appeal")
    assert a["details"] == "I was hacked" and a["reason"] == "appeal"

    # appeals are not regular open complaints
    assert admin.get("/api/admin/complaints?status=open").get_json()["total"] == 0

    resp = resolve(admin, a["id"], "unban", note="welcome back")
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["unbanned"] is True
    assert (data["complaint"]["status"], data["complaint"]["action"]) == ("resolved", "unban")

    assert app.test_client().post(
        "/auth/login", json={"username": "bob", "password": USER_PW}).status_code == 200
    assert bob.get("/auth/user").status_code == 200


def test_appeal_by_email_works(bob, admin, app):
    ban(admin)
    assert appeal(app, email="BOB@example.com").status_code == 202
    assert admin.get("/api/admin/complaints?status=appeal").get_json()["total"] == 1


def test_appeal_reject_keeps_the_ban(bob, admin, app):
    ban(admin)
    appeal(app, username="bob")
    aid = admin.get("/api/admin/complaints?status=appeal").get_json()["items"][0]["id"]
    resp = resolve(admin, aid, "reject", note="no")
    assert resp.get_json()["complaint"]["status"] == "rejected"
    assert bob.get("/auth/user").status_code == 403
    assert resolve(admin, aid, "unban").status_code == 409


def test_appeal_does_not_reveal_accounts(bob, admin, app):
    """Unknown, not banned and banned accounts all get the same answer, and
    only the banned one creates an appeal."""
    ban(admin)
    answers = [appeal(app, username=name) for name in ("nobody", "root", "bob")]
    answers.append(appeal(app, email="ghost@example.com"))
    assert {r.status_code for r in answers} == {202}
    assert len({r.get_data() for r in answers}) == 1

    items = admin.get("/api/admin/complaints").get_json()["items"]
    assert [(i["target_id"], i["status"]) for i in items] == [("bob", "appeal")]


def test_one_pending_appeal_per_account(bob, admin, app):
    ban(admin)
    for _ in range(3):
        assert appeal(app, username="bob").status_code == 202
    assert admin.get("/api/admin/complaints?status=appeal").get_json()["total"] == 1


def test_appeal_is_throttled(bob, admin, app):
    ban(admin)
    for _ in range(5):
        assert appeal(app, username="nobody").status_code == 202
    resp = appeal(app, username="bob")
    assert resp.status_code == 429 and int(resp.headers["Retry-After"]) > 0
    assert admin.get("/api/admin/complaints?status=appeal").get_json()["total"] == 0


def test_appeal_validation(app, env):
    assert appeal(app, reason="x").status_code == 400  # nobody named
    assert appeal(app, username="bob", reason="   ").status_code == 400


def test_appeal_needs_no_token_even_with_banned_cookie(bob, admin):
    """The banned user's browser still sends its (now refused) cookie."""
    ban(admin)
    resp = bob.post("/api/complaints/appeal", json={"username": "bob", "reason": "please"})
    assert resp.status_code == 202
    assert admin.get("/api/admin/complaints?status=appeal").get_json()["total"] == 1


# -------------------------------------------------------------------- mail


def test_mail_on_complaint_ban_goes_to_offender_and_reporter(alice, bob, admin, monkeypatch):
    cid = report(alice).get_json()["id"]
    with SmtpTestServer() as srv:
        smtp_env(monkeypatch, srv.port)
        assert resolve(admin, cid, "ban", note="spam").status_code == 200
        assert wait_for(lambda: len(srv.messages) == 2)

    by_rcpt = {m["to"][0]: m["data"] for m in srv.messages}
    assert "banned" in by_rcpt["bob@example.com"] and "spam" in by_rcpt["bob@example.com"]
    assert f"complaint #{cid}" in by_rcpt["alice@example.com"]
    assert "resolved" in by_rcpt["alice@example.com"]


def test_mail_on_appeal_decisions(bob, admin, app, monkeypatch):
    ban(admin)
    appeal(app, username="bob")
    aid = admin.get("/api/admin/complaints?status=appeal").get_json()["items"][0]["id"]

    with SmtpTestServer() as srv:
        smtp_env(monkeypatch, srv.port)
        resolve(admin, aid, "reject", note="sorry")
        assert wait_for(lambda: len(srv.messages) == 1)
        assert srv.messages[0]["to"] == ["bob@example.com"]
        assert "rejected" in srv.messages[0]["data"] and "sorry" in srv.messages[0]["data"]

        appeal(app, username="bob")
        aid = admin.get("/api/admin/complaints?status=appeal").get_json()["items"][0]["id"]
        resolve(admin, aid, "unban")
        assert wait_for(lambda: len(srv.messages) == 2)
        assert "unbanned" in srv.messages[1]["data"]


def test_mail_failure_does_not_break_resolve(alice, bob, admin, monkeypatch):
    from tests.helpers.smtp_server import free_port

    smtp_env(monkeypatch, free_port())
    monkeypatch.setenv("SMTP_TIMEOUT", "1")
    cid = report(alice).get_json()["id"]
    assert resolve(admin, cid, "ban").status_code == 200


# ---------------------------------------------------------------- schema


def test_complaints_table_is_added_to_an_old_database(env):
    """An older database without the new tables gets them on setup."""
    from sqlalchemy import inspect

    from swingmusic.db.engine import DbEngine
    from swingmusic.db.moderation import ComplaintTable, ModerationLogTable, ensure_tables

    for table in (ComplaintTable, ModerationLogTable):
        table.__table__.drop(DbEngine.engine)
    assert "complaints" not in inspect(DbEngine.engine).get_table_names()

    ensure_tables()
    ensure_tables()  # idempotent
    names = inspect(DbEngine.engine).get_table_names()
    assert {"complaints", "moderation_log", "user"} <= set(names)
