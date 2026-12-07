"""
Account bans.

The ban state lives in the user's ``extra`` JSON column, so the ``user``
table schema does not change::

    extra["banned"] = {"until": <unix ts | None = forever>,
                       "reason": str, "by": <admin username>, "at": <unix ts>}

A ban whose ``until`` has passed is not active any more; it is removed the
next time it is looked at (login or an authenticated request).

Enforcement happens in two places:
- ``/auth/login`` and ``/api/auth/login`` refuse a banned account with 403
  ``{"error": "banned"}`` (only after the password matched, so the ban status
  of an account is not revealed to strangers);
- the JWT ``user_lookup_loader`` (``app_builder.config_jwt``) refuses every
  token of a banned account, so tokens issued before the ban stop working.
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import threading
import time
from typing import Any

from swingmusic.db.userdata import UserTable
from swingmusic.lib import mailer

log = logging.getLogger("swingmusic.moderation")

# serialises read-modify-write of ``user.extra``
_extra_lock = threading.RLock()


def now() -> float:
    """Current unix time (a function so tests can move the clock)."""
    return time.time()


# ------------------------------------------------------------------ extra


def normalize_extra(value: Any) -> dict[str, Any]:
    """
    ``user.extra`` as a dict. Older rows may hold ``NULL``, a JSON string
    (sometimes encoded twice) or garbage; anything unusable becomes ``{}``.
    """
    for _ in range(3):
        if isinstance(value, dict):
            return dict(value)
        if isinstance(value, (str, bytes)):
            try:
                value = json.loads(value)
            except (TypeError, ValueError):
                return {}
            continue
        return {}
    return value if isinstance(value, dict) else {}


def _get(user, key: str, default=None):
    if isinstance(user, dict):
        return user.get(key, default)
    return getattr(user, key, default)


def update_extra(user_id: int, changes: dict[str, Any], remove: tuple[str, ...] = ()):
    """Merge ``changes`` into the stored ``extra`` of a user (keys in ``remove`` dropped)."""
    with _extra_lock:
        user = UserTable.get_by_id(user_id)
        if user is None:
            return None
        extra = normalize_extra(user.extra)
        extra.update(changes)
        for key in remove:
            extra.pop(key, None)
        UserTable.update_one({"id": user_id, "extra": extra})
        return extra


# ------------------------------------------------------------------- bans


def ban_record(user) -> dict[str, Any] | None:
    """The stored ban of ``user`` (a ``User`` or a dict), active or not."""
    record = normalize_extra(_get(user, "extra")).get("banned")
    return record if isinstance(record, dict) else None


def is_active(record: dict[str, Any] | None, at: float | None = None) -> bool:
    if not record:
        return False
    until = record.get("until")
    if until is None:
        return True
    try:
        return float(until) > (now() if at is None else at)
    except (TypeError, ValueError):
        return True  # unreadable expiry: treat as permanent rather than lift it


def active_ban(user, cleanup: bool = True) -> dict[str, Any] | None:
    """
    The ban of ``user`` if it is in force. An expired ban is removed from
    the database (``cleanup``) and ``None`` is returned.
    """
    record = ban_record(user)
    if record is None:
        return None
    if is_active(record):
        return record

    if cleanup and _get(user, "id") is not None:
        with _extra_lock:
            fresh = UserTable.get_by_id(_get(user, "id"))
            # only drop it if nobody re-banned the account meanwhile
            if fresh is not None and ban_record(fresh) == record:
                update_extra(fresh.id, {}, remove=("banned",))
                log.info("ban of %s expired and was lifted", _get(user, "username"))
    return None


def iso(ts: float | int | None) -> str | None:
    if ts is None:
        return None
    return dt.datetime.fromtimestamp(float(ts), dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def parse_until(value: Any) -> int | None:
    """
    ``None``/empty -> ``None`` (permanent). Accepts a unix timestamp (number or
    numeric string) or an ISO 8601 date/datetime; without a timezone it is
    UTC. Raises ``ValueError`` for anything else or a moment in the past.
    """
    if value is None or (isinstance(value, str) and not value.strip()):
        return None

    if isinstance(value, bool):
        raise ValueError("invalid date")

    if isinstance(value, (int, float)):
        ts = float(value)
    else:
        text = str(value).strip()
        try:
            ts = float(text)
        except ValueError:
            try:
                parsed = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
            except ValueError as e:
                raise ValueError("until must be an ISO 8601 date or a unix timestamp") from e
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=dt.timezone.utc)
            ts = parsed.timestamp()

    if ts <= now():
        raise ValueError("until must be in the future")
    return int(ts)


def describe(record: dict[str, Any]) -> dict[str, Any]:
    """Public view of a ban record."""
    until = record.get("until")
    return {
        "reason": record.get("reason") or "",
        "until": iso(until),
        "until_ts": until,
        "permanent": until is None,
        "by": record.get("by"),
        "at": iso(record.get("at")),
        "at_ts": record.get("at"),
    }


def banned_message(record: dict[str, Any]) -> str:
    until = record.get("until")
    when = "permanently" if until is None else f"until {iso(until)}"
    reason = (record.get("reason") or "").strip()
    return f"Account is banned {when}" + (f": {reason}" if reason else "")


def banned_response(record: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """The 403 body returned to a banned account (login or any request)."""
    body = {"msg": banned_message(record), "error": "banned"}
    body.update(describe(record))
    return body, 403


def active_admins(exclude_id: int | None = None) -> list:
    return [
        u
        for u in UserTable.get_all()
        if "admin" in (u.roles or []) and u.id != exclude_id and active_ban(u, False) is None
    ]


class BanError(Exception):
    def __init__(self, msg: str, error: str, status: int = 400):
        super().__init__(msg)
        self.msg, self.error, self.status = msg, error, status

    def response(self):
        return {"msg": self.msg, "error": self.error}, self.status


def ban_user(target, actor: str, reason: str = "", until: int | None = None,
             source: dict[str, Any] | None = None) -> dict[str, Any]:
    """
    Ban ``target`` (a ``User``). Raises ``BanError`` for self-bans and for
    the last active admin. Writes the audit log and e-mails the user.
    """
    if target.username == actor:
        raise BanError("You cannot ban yourself", "cannot_ban_self")

    if "admin" in (target.roles or []) and not active_admins(exclude_id=target.id):
        raise BanError("Cannot ban the last admin", "last_admin")

    record = {
        "until": until,
        "reason": (reason or "").strip()[:500],
        "by": actor,
        "at": int(now()),
    }
    update_extra(target.id, {"banned": record})
    audit(actor, "ban", "user", target.username,
          {"until": until, "reason": record["reason"], **(source or {})})
    notify_user(
        target,
        "Your Swing Music account has been banned",
        f"Hi {target.username},\n\n{banned_message(record)}.\n\n"
        "If you think this is a mistake, you can appeal from the login screen.\n",
    )
    return record


def unban_user(target, actor: str, source: dict[str, Any] | None = None) -> bool:
    """Lift the ban of ``target``; ``False`` if there was none."""
    if ban_record(target) is None:
        return False

    update_extra(target.id, {}, remove=("banned",))
    audit(actor, "unban", "user", target.username, source)
    notify_user(
        target,
        "Your Swing Music account has been unbanned",
        f"Hi {target.username},\n\nthe ban on your account has been lifted. "
        "You can log in again.\n",
    )
    return True


def list_active_bans() -> list[dict[str, Any]]:
    bans = []
    for user in UserTable.get_all():
        record = active_ban(user, cleanup=False)
        if record is not None:
            bans.append({"id": user.id, "username": user.username, **describe(record)})
    return sorted(bans, key=lambda b: b["at_ts"] or 0, reverse=True)


# ------------------------------------------------------------ audit / mail


def audit(actor: str, action: str, target_type: str, target_id: str,
          details: dict[str, Any] | None = None):
    """Log a moderation action to the logger and the ``moderation_log`` table."""
    log.warning("moderation: %s %s %s:%s %s", actor, action, target_type, target_id,
                details or "")
    try:
        from swingmusic.db.moderation import ModerationLogTable

        ModerationLogTable.add(actor, action, target_type, target_id, details)
    except Exception as e:  # the action itself must not fail because of the log
        log.error("moderation log write failed: %s", e)


def user_email(user) -> str:
    return mailer.normalize_email(normalize_extra(_get(user, "extra")).get("email"))


def _send(email: str, subject: str, body: str):
    try:
        mailer.send_mail([email], subject, body)
    except (mailer.MailerError, ValueError, OSError) as e:
        log.warning("moderation e-mail to %s not sent: %s", email, e)


def notify_user(user, subject: str, body: str) -> bool:
    """
    E-mail ``user`` in a background thread if SMTP is configured and the
    account has an address. Never raises; returns whether a mail was queued.
    """
    email = user_email(user)
    if not mailer.is_valid_email(email) or not mailer.is_configured():
        return False
    threading.Thread(target=_send, args=(email, subject, body), daemon=True).start()
    return True
