"""
Admin user management: /auth/users, /auth/profile/create|update|delete.
Passwords (or their hashes) must never appear in a response, only admins may
list/manage accounts, and the last admin can be neither deleted nor demoted.
"""

import pytest

ADMIN_PW = "admin-password"
USER_PW = "user-password"


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    from swingmusic.api import account

    for var in ("SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD", "SMTP_FROM",
                "SMTP_SECURITY", "SWINGMUSIC_REGISTRATION"):
        monkeypatch.delenv(var, raising=False)
    account.throttle.reset()
    yield
    account.throttle.reset()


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
                  json={"email": "root@example.com", "password": ADMIN_PW, "username": "root"})
    assert resp.status_code == 201
    return c


def create_user(admin_client, username="bob", password=USER_PW):
    return admin_client.post("/auth/profile/create",
                             json={"username": username, "password": password})


def walk(value):
    """Every key anywhere in a JSON document."""
    if isinstance(value, dict):
        for k, v in value.items():
            yield k
            yield from walk(v)
    elif isinstance(value, list):
        for v in value:
            yield from walk(v)


# ------------------------------------------------------------- GET /auth/users


def test_admin_lists_all_users_without_passwords(admin, app):
    assert create_user(admin).status_code == 200
    for query in ("", "?simplified=true", "?simplified=false"):
        resp = admin.get("/auth/users" + query)
        assert resp.status_code == 200
        data = resp.get_json()
        assert {u["username"] for u in data["users"]} == {"root", "bob"}
        assert "password" not in set(walk(data))
        assert "usersOnLogin" in data["settings"]


def test_admin_sees_everyone_even_if_login_picker_is_disabled(admin, app, env):
    create_user(admin)
    env.config.usersOnLogin = False
    data = admin.get("/auth/users").get_json()
    assert {u["username"] for u in data["users"]} == {"root", "bob"}


def test_non_admin_cannot_list_users(admin, app):
    create_user(admin)
    bob = login(app, "bob", USER_PW)
    for query in ("", "?simplified=true"):
        resp = bob.get("/auth/users" + query)
        assert resp.status_code == 403
        assert "users" not in resp.get_json()


def test_anonymous_login_picker_gets_only_public_fields(admin, app, env):
    create_user(admin)
    env.config.usersOnLogin = True
    anon = app.test_client()
    data = anon.get("/auth/users?simplified=false").get_json()
    assert {u["username"] for u in data["users"]} == {"root", "bob"}
    for user in data["users"]:
        assert set(user) == {"id", "username", "image", "firstname"}
    assert data["settings"] == {}

    env.config.usersOnLogin = False
    assert anon.get("/auth/users").get_json()["users"] == []


# ----------------------------------------------------- POST /auth/profile/create


@pytest.mark.parametrize("password", ["", "short", "1234567"])
def test_create_user_rejects_weak_passwords(admin, password):
    resp = create_user(admin, password=password)
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "weak_password"


def test_first_user_also_needs_a_strong_password(env, client):
    from swingmusic.db.userdata import UserTable

    resp = client.post("/auth/profile/create", json={"username": "first", "password": "123"})
    assert resp.status_code == 400 and resp.get_json()["error"] == "weak_password"
    assert list(UserTable.get_all()) == []

    ok = client.post("/auth/profile/create", json={"username": "first", "password": "12345678"})
    assert ok.status_code == 200
    assert ok.get_json()["user"]["roles"] == ["admin"]
    assert "password" not in ok.get_json()["user"]


def test_create_user_requires_username(admin):
    assert create_user(admin, username="  ").status_code == 400


def test_created_user_response_has_no_password(admin):
    resp = create_user(admin)
    assert resp.status_code == 200
    assert resp.get_json()["username"] == "bob"
    assert resp.get_json()["roles"] == []
    assert "password" not in resp.get_json()


def test_non_admin_cannot_create_users(admin, app):
    create_user(admin)
    bob = login(app, "bob", USER_PW)
    assert create_user(bob, username="eve").status_code == 403


# ------------------------------------------------------ PUT /auth/profile/update


def bob_id(admin):
    users = admin.get("/auth/users").get_json()["users"]
    return next(u["id"] for u in users if u["username"] == "bob")


def test_admin_changes_password_without_leaking_hash(admin, app):
    from swingmusic.db.userdata import UserTable

    create_user(admin)
    uid = bob_id(admin)
    resp = admin.put("/auth/profile/update", json={"id": uid, "password": "brand-new-pass"})
    assert resp.status_code == 200
    body = resp.get_json()
    assert "password" not in set(walk(body))
    assert UserTable.get_by_id(uid).password not in resp.get_data(as_text=True)

    login(app, "bob", "brand-new-pass")
    bad = app.test_client().post("/auth/login", json={"username": "bob", "password": USER_PW})
    assert bad.status_code == 401


def test_password_change_enforces_policy(admin, app):
    create_user(admin)
    resp = admin.put("/auth/profile/update", json={"id": bob_id(admin), "password": "short"})
    assert resp.status_code == 400 and resp.get_json()["error"] == "weak_password"
    login(app, "bob", USER_PW)  # unchanged

    bob = login(app, "bob", USER_PW)
    own = bob.put("/auth/profile/update", json={"password": "1234"})
    assert own.status_code == 400


def test_cannot_demote_last_admin(admin, app):
    from swingmusic.db.userdata import UserTable

    root = UserTable.get_by_username("root")
    resp = admin.put("/auth/profile/update", json={"id": root.id, "roles": []})
    assert resp.status_code == 400
    assert UserTable.get_by_username("root").roles == ["admin"]

    # with a second admin the demotion is allowed
    create_user(admin)
    uid = bob_id(admin)
    assert admin.put("/auth/profile/update", json={"id": uid, "roles": ["admin"]}).status_code == 200
    resp = admin.put("/auth/profile/update", json={"id": root.id, "roles": []})
    assert resp.status_code == 200 and resp.get_json()["roles"] == []


def test_non_admin_cannot_change_roles_or_others(admin, app):
    from swingmusic.db.userdata import UserTable

    create_user(admin)
    create_user(admin, username="carol")
    bob = login(app, "bob", USER_PW)
    carol = UserTable.get_by_username("carol")

    assert bob.put("/auth/profile/update", json={"roles": ["admin"]}).status_code == 403
    assert bob.put("/auth/profile/update",
                   json={"id": carol.id, "password": "hijacked-pass"}).status_code == 403
    assert UserTable.get_by_username("bob").roles == []


# --------------------------------------------------- DELETE /auth/profile/delete


def test_cannot_delete_last_admin(admin, app):
    from swingmusic.db.userdata import UserTable

    # self-deletion is refused outright
    assert admin.delete("/auth/profile/delete", json={"username": "root"}).status_code == 400

    # a second admin cannot remove the last *other* admin either once it is alone
    create_user(admin)
    admin.put("/auth/profile/update", json={"id": bob_id(admin), "roles": ["admin"]})
    bob = login(app, "bob", USER_PW)
    assert bob.delete("/auth/profile/delete", json={"username": "root"}).status_code == 200
    assert UserTable.get_by_username("root") is None

    create_user(bob, username="carol")
    carol_id = UserTable.get_by_username("carol").id
    bob.put("/auth/profile/update", json={"id": carol_id, "roles": []})
    # bob is the only admin now: nobody can delete him
    assert bob.delete("/auth/profile/delete", json={"username": "bob"}).status_code == 400
    assert UserTable.get_by_username("bob") is not None


def test_delete_regular_user_and_unknown(admin, app):
    from swingmusic.db.userdata import UserTable

    create_user(admin)
    assert admin.delete("/auth/profile/delete", json={"username": "bob"}).status_code == 200
    assert UserTable.get_by_username("bob") is None
    assert admin.delete("/auth/profile/delete", json={"username": "ghost"}).status_code == 404


def test_non_admin_cannot_delete(admin, app):
    create_user(admin)
    create_user(admin, username="carol")
    bob = login(app, "bob", USER_PW)
    assert bob.delete("/auth/profile/delete", json={"username": "carol"}).status_code == 403
