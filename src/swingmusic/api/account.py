"""
E-mail based accounts and SMTP notifications.

``POST /api/auth/register``  create an account from e-mail + password
``POST /api/auth/login``     log in with e-mail (or username) + password
``GET  /api/notify/status``  whether SMTP is configured (+ host/sender, no secrets)
``POST /api/notify``         send an e-mail notification over SMTP
``POST /api/notify/test``    admin: send a test e-mail to the caller's own address

The e-mail is stored in the user's ``extra`` JSON column (``extra["email"]``),
so existing databases need no schema change. Tokens are the same JWTs that
``/auth/login`` issues: the response carries ``accesstoken``/``refreshtoken``
for mobile clients and sets the access cookie for the web client.

Registration rules:
- the very first account becomes the admin (same as ``/auth/profile/create``);
- afterwards self-registration is allowed unless
  ``SWINGMUSIC_REGISTRATION=closed``; such accounts get no roles.
"""

from __future__ import annotations

import logging
import os
import re
import threading
import time
from collections import defaultdict, deque

from flask import jsonify, request
from flask_jwt_extended import current_user, set_access_cookies
from flask_openapi3 import APIBlueprint, Tag
from pydantic import BaseModel, Field

from swingmusic.api.auth import create_new_token
from swingmusic.db.userdata import UserTable
from swingmusic.lib import bans, mailer
from swingmusic.store.general import GeneralStore
from swingmusic.store.homepage import HomepageStore
from swingmusic.utils.auth import (
    check_password,
    hash_password,
    is_reserved_username,
    password_error,
)
from swingmusic.utils.threading import background

log = logging.getLogger(__name__)

auth_tag = Tag(name="Account", description="E-mail registration and login")
notify_tag = Tag(name="Notify", description="E-mail notifications over SMTP")

api = APIBlueprint(
    "api_account", __name__, url_prefix="/api/auth", abp_tags=[auth_tag]
)
notify_api = APIBlueprint(
    "api_notify", __name__, url_prefix="/api/notify", abp_tags=[notify_tag]
)

USERNAME_RE = re.compile(r"[^a-zA-Z0-9._-]+")

# Serialises "is this the first user?" + insert, so two simultaneous first
# registrations cannot both become admin, and e-mail uniqueness holds.
_register_lock = threading.Lock()


def registration_open() -> bool:
    value = (os.environ.get("SWINGMUSIC_REGISTRATION") or "open").strip().lower()
    return value not in ("closed", "0", "false", "off", "no")


# ---------------------------------------------------------------- throttling


class LoginThrottle:
    """
    Per-client limit on failed logins: ``limit`` failures inside ``window``
    seconds block further attempts until the oldest failure expires.
    """

    def __init__(self, limit: int = 10, window: float = 300.0):
        self.limit = limit
        self.window = window
        self._failures: dict[str, deque[float]] = defaultdict(deque)
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> deque[float]:
        q = self._failures[key]
        while q and now - q[0] > self.window:
            q.popleft()
        if not q:
            self._failures.pop(key, None)
            q = self._failures[key]
        return q

    def retry_after(self, key: str) -> int:
        """Seconds until the client may try again, 0 if not blocked."""
        with self._lock:
            now = time.monotonic()
            q = self._prune(key, now)
            if len(q) < self.limit:
                return 0
            return max(1, int(self.window - (now - q[0])) + 1)

    def fail(self, key: str):
        with self._lock:
            self._prune(key, time.monotonic()).append(time.monotonic())

    def reset(self, key: str | None = None):
        with self._lock:
            if key is None:
                self._failures.clear()
            else:
                self._failures.pop(key, None)


throttle = LoginThrottle()


def _client_key() -> str:
    return request.remote_addr or "unknown"


# ------------------------------------------------------------------- helpers


def user_email(user) -> str:
    # ``extra`` may be a JSON string in older rows
    return bans.user_email(user)


def find_user_by_email(email: str):
    email = mailer.normalize_email(email)
    if not email:
        return None
    for user in UserTable.get_all():
        if user_email(user) == email:
            return user
    return None


def _unique_username(wanted: str) -> str:
    base = USERNAME_RE.sub("", wanted or "")[:32].strip("._-") or "user"
    if is_reserved_username(base):
        base = f"{base}1"

    name, n = base, 1
    while UserTable.get_by_username(name) is not None:
        n += 1
        name = f"{base}{n}"
    return name


def _token_response(user, status: int = 200):
    payload = create_new_token(user.todict())
    payload["user"] = user.todict()
    res = jsonify(payload)
    set_access_cookies(res, payload["accesstoken"], max_age=payload["maxage"])
    return res, status


def _send_welcome(email: str, username: str):
    try:
        mailer.send_mail(
            email,
            "Welcome to Swing Music",
            f"Hi {username},\n\nyour Swing Music account has been created.\n"
            f"Log in with this e-mail address and your password.\n",
        )
    except (mailer.MailerError, ValueError) as e:
        log.warning("Welcome e-mail to %s not sent: %s", email, e)


# ------------------------------------------------------------------ endpoints


class RegisterBody(BaseModel):
    email: str = Field(description="E-mail address", example="me@example.com")
    password: str = Field(description="Password (min. 8 characters)")
    username: str = Field("", description="Display/login name (optional)")


@api.post("/register")
def register(body: RegisterBody):
    """
    Create an account with e-mail and password. Returns tokens (201).
    """
    email = mailer.normalize_email(body.email)
    if not mailer.is_valid_email(email):
        return {"msg": "Invalid e-mail address", "error": "invalid_email"}, 400

    weak = password_error(body.password)
    if weak:
        return weak, 400

    wanted = (body.username or "").strip()
    if wanted and is_reserved_username(wanted):
        return {"msg": "This username is reserved", "error": "username_reserved"}, 400

    with _register_lock:
        users = list(UserTable.get_all())
        first_user = not users

        if not first_user and not registration_open():
            return {"msg": "Registration is closed", "error": "registration_closed"}, 403

        if any(user_email(u) == email for u in users):
            return {"msg": "E-mail already registered", "error": "email_taken"}, 409

        if wanted:
            if UserTable.get_by_username(wanted) is not None:
                return {"msg": "Username already exists", "error": "username_taken"}, 409
            username = wanted
        else:
            username = _unique_username(email.split("@", 1)[0])

        UserTable.insert_one(
            {
                "username": username,
                "password": hash_password(body.password),
                "roles": ["admin"] if first_user else [],
                "extra": {"email": email},
            }
        )
        user = UserTable.get_by_username(username)

    if user is None:
        return {"msg": "Failed to create user"}, 500

    if first_user:
        GeneralStore.admin_exists = True

    try:
        HomepageStore.entries["recently_played"].add_new_user(user.id)
    except (KeyError, AttributeError):
        pass

    if mailer.is_configured():
        background(_send_welcome)(email, username)

    return _token_response(user, 201)


class EmailLoginBody(BaseModel):
    email: str = Field(description="E-mail address (a username is accepted too)")
    password: str = Field(description="The password")


@api.post("/login")
def email_login(body: EmailLoginBody):
    """
    Log in with e-mail (or username) and password.
    """
    key = _client_key()
    wait = throttle.retry_after(key)
    if wait:
        res = jsonify({"msg": "Too many failed attempts, try again later", "error": "throttled"})
        res.headers["Retry-After"] = str(wait)
        return res, 429

    login = (body.email or "").strip()
    if "@" in login:
        user = find_user_by_email(login)
    else:
        user = UserTable.get_by_username(login) if login else None

    ok, with_legacy = (False, False)
    if user is not None:
        ok, with_legacy = check_password(body.password, user.password)
    else:
        # same work as a real check, so timing does not reveal unknown accounts
        check_password(body.password, "0" * 64)

    if not ok:
        throttle.fail(key)
        return {"msg": "Invalid e-mail or password", "error": "invalid_credentials"}, 401

    throttle.reset(key)

    # checked after the password, so strangers cannot probe for bans
    ban = bans.active_ban(user)
    if ban is not None:
        return bans.banned_response(ban)

    if with_legacy:
        UserTable.update_one({"id": user.id, "password": hash_password(body.password)})

    return _token_response(user)


@notify_api.get("/status")
def notify_status():
    """
    Whether outgoing e-mail is configured on this server.

    ``configured`` is kept for old clients; ``host``/``from`` help the admin
    panel show what is in use. Credentials are never returned. A broken
    configuration (e.g. bad ``SMTP_SECURITY``) is reported as not configured
    with an ``error`` hint.
    """
    try:
        config = mailer.get_config()
    except mailer.MailerNotConfigured as e:
        return {"configured": False, "host": None, "from": None, "error": str(e)}

    if config is None:
        return {"configured": False, "host": None, "from": None}

    return {"configured": True, "host": config.host, "from": config.sender}


@notify_api.post("/test")
def notify_test():
    """
    Admin only: send a test e-mail to the caller's registered address.
    """
    if "admin" not in (current_user["roles"] or []):
        return {"msg": "Only admins can do that!", "error": "forbidden"}, 403

    try:
        config = mailer.get_config()
    except mailer.MailerNotConfigured as e:
        return {"msg": f"SMTP is not configured: {e}", "error": "smtp_not_configured"}, 503
    if config is None:
        return {"msg": "SMTP is not configured", "error": "smtp_not_configured"}, 503

    own = mailer.normalize_email((current_user.get("extra") or {}).get("email"))
    if not mailer.is_valid_email(own):
        return {"msg": "No recipient: your account has no e-mail", "error": "no_recipient"}, 400

    try:
        sent = mailer.send_mail(
            [own],
            "Swing Music: test e-mail",
            f"Hi {current_user['username']},\n\n"
            "this is a test message from your Swing Music server.\n"
            "If you can read it, outgoing e-mail works.\n",
            config=config,
        )
    except mailer.MailerError as e:
        log.error("SMTP test e-mail failed: %s", e)
        return {"msg": "SMTP server error", "error": "smtp_error"}, 502

    return {"sent": sent, "recipients": [own], "host": config.host, "from": config.sender}


class NotifyBody(BaseModel):
    subject: str = Field(description="Subject line", max_length=200)
    message: str = Field(description="Plain-text body", max_length=20000)
    to: list[str] = Field(
        default_factory=list,
        description="Recipients (admins only). Empty = the caller's own e-mail.",
    )


@notify_api.post("")
def notify(body: NotifyBody):
    """
    Send an e-mail notification. Admins may address any recipients (max 50);
    other users can only notify their own registered e-mail.
    """
    if not body.subject.strip():
        return {"msg": "Subject is required", "error": "invalid_request"}, 400

    is_admin = "admin" in (current_user["roles"] or [])
    own = mailer.normalize_email((current_user.get("extra") or {}).get("email"))
    recipients = [mailer.normalize_email(r) for r in body.to if r.strip()]

    if not recipients:
        if not own:
            return {"msg": "No recipient: your account has no e-mail", "error": "no_recipient"}, 400
        recipients = [own]
    elif not is_admin and any(r != own for r in recipients):
        return {"msg": "Only admins can notify other addresses", "error": "forbidden"}, 403

    if len(recipients) > 50:
        return {"msg": "At most 50 recipients", "error": "invalid_request"}, 400

    bad = [r for r in recipients if not mailer.is_valid_email(r)]
    if bad:
        return {"msg": f"Invalid e-mail address: {bad[0]}", "error": "invalid_email"}, 400

    try:
        sent = mailer.send_mail(recipients, body.subject, body.message)
    except mailer.MailerNotConfigured as e:
        return {"msg": f"SMTP is not configured: {e}", "error": "smtp_not_configured"}, 503
    except mailer.MailerError as e:
        log.error("SMTP notification failed: %s", e)
        return {"msg": "SMTP server error", "error": "smtp_error"}, 502

    return {"sent": sent, "recipients": recipients}
