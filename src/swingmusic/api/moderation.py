"""
Moderation: account bans, complaints, ban appeals and the audit log.

Users (JWT):

``POST /api/complaints``          ``{target_type, target_id, reason, details?}`` -> 201
``GET  /api/complaints/mine``     own complaints with status/resolution

Anyone (no token, throttled, always 202):

``POST /api/complaints/appeal``   ``{username | email, reason}`` appeal a ban

Admin only (403 otherwise):

``GET  /api/admin/complaints``                  ``?status=open|appeal|...&limit&offset``
``POST /api/admin/complaints/<id>/resolve``     ``{action, note?, ban_until?}``

``POST /api/admin/users/<username>/ban``    ``{"reason"?, "until"?}`` ban an account
``POST /api/admin/users/<username>/unban``  lift a ban
``GET  /api/admin/users/bans``              active bans
``GET  /api/admin/moderation/log``          audit log (``limit``/``offset``)

``until`` is an ISO 8601 date/datetime (UTC when no timezone is given) or a
unix timestamp; ``null``/missing means a permanent ban. See ``lib/bans.py``
for how bans are stored and enforced.
"""

from __future__ import annotations

import threading
from typing import Any, Optional, Union

from flask import jsonify
from flask_jwt_extended import current_user
from flask_openapi3 import APIBlueprint, Tag
from pydantic import BaseModel, Field
from sqlalchemy import select

from swingmusic.api.account import LoginThrottle, _client_key, find_user_by_email
from swingmusic.api.auth import admin_required
from swingmusic.db.engine import DbEngine
from swingmusic.db.libdata import TrackTable
from swingmusic.db.moderation import (
    COMPLAINT_STATUSES,
    TARGET_TYPES,
    ComplaintTable,
    ModerationLogTable,
)
from swingmusic.db.userdata import PlaylistTable, UserTable
from swingmusic.lib import bans

admin_tag = Tag(name="Moderation", description="Bans, complaints and appeals (admin)")

admin_api = APIBlueprint(
    "api_moderation_admin", __name__, url_prefix="/api/admin", abp_tags=[admin_tag]
)

UntilValue = Optional[Union[int, float, str]]


class UserPath(BaseModel):
    username: str = Field(description="Username of the account")


class BanBody(BaseModel):
    reason: str = Field("", description="Shown to the user", max_length=500)
    until: UntilValue = Field(
        None, description="ISO 8601 date/datetime or unix ts; null = permanent"
    )


class PageQuery(BaseModel):
    limit: int = Field(50, ge=1, le=500)
    offset: int = Field(0, ge=0)


def _invalid(msg: str, error: str = "invalid_request", status: int = 400):
    return {"msg": msg, "error": error}, status


def _page(items: list[Any], total: int, query: PageQuery) -> dict[str, Any]:
    return {"items": items, "total": total, "limit": query.limit, "offset": query.offset}


def _target_user(username: str):
    user = UserTable.get_by_username(username)
    if user is None:
        return None, ({"msg": "User not found", "error": "not_found"}, 404)
    return user, None


@admin_api.get("/users/bans")
@admin_required()
def list_bans():
    """
    Active bans (expired ones are left out).
    """
    return {"bans": bans.list_active_bans()}


@admin_api.post("/users/<username>/ban")
@admin_required()
def ban(path: UserPath, body: BanBody):
    """
    Ban an account. The user cannot log in and all its tokens stop working
    until ``until`` (or forever). Banning an already banned account replaces
    the ban. Not allowed: yourself, the last active admin.
    """
    target, error = _target_user(path.username)
    if error:
        return error

    try:
        until = bans.parse_until(body.until)
    except ValueError as e:
        return _invalid(str(e), "invalid_until")

    try:
        record = bans.ban_user(target, current_user["username"], body.reason, until)
    except bans.BanError as e:
        return e.response()

    return {"username": target.username, "banned": True, **bans.describe(record)}


@admin_api.post("/users/<username>/unban")
@admin_required()
def unban(path: UserPath):
    """
    Lift the ban of an account (``changed`` is false if it was not banned).
    """
    target, error = _target_user(path.username)
    if error:
        return error

    changed = bans.unban_user(target, current_user["username"])
    return {"username": target.username, "banned": False, "changed": changed}


@admin_api.get("/moderation/log")
@admin_required()
def moderation_log(query: PageQuery):
    """
    Moderation audit log, newest first.
    """
    items, total = ModerationLogTable.list(query.limit, query.offset)
    return _page(items, total, query)


# =============================================================== complaints

complaints_tag = Tag(name="Complaints", description="Reports and ban appeals")

complaints_api = APIBlueprint(
    "api_complaints", __name__, url_prefix="/api/complaints", abp_tags=[complaints_tag]
)

REASONS = (
    "spam",
    "abuse",
    "harassment",
    "copyright",
    "inappropriate",
    "impersonation",
    "other",
)

# action -> final status, per pending status
ACTIONS = {
    "open": {"ban": "resolved", "reject": "rejected", "dismiss": "resolved"},
    "appeal": {"unban": "resolved", "reject": "rejected", "dismiss": "resolved"},
}

# one decision at a time: check status -> act -> close is not split by
# another admin, and the per-user dedup check + insert is atomic
_complaints_lock = threading.Lock()

# anonymous appeals: every request counts, 5 per hour per client address
appeal_throttle = LoginThrottle(limit=5, window=3600.0)

APPEAL_ACCEPTED = {
    "msg": "If this account is banned, the appeal has been submitted",
    "status": "accepted",
}


def _target_exists(target_type: str, target_id: str) -> bool:
    if target_type == "user":
        return UserTable.get_by_username(target_id) is not None
    if target_type == "track":
        with DbEngine.manager() as conn:
            row = conn.execute(
                select(TrackTable.id).where(TrackTable.trackhash == target_id).limit(1)
            ).first()
        return row is not None
    if target_type == "playlist":
        return target_id.isdigit() and PlaylistTable.get_by_id(int(target_id)) is not None
    # comments do not exist on this server yet: accepted as given
    return True


def _with_reporters(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    names = {u.id: u.username for u in UserTable.get_all()}
    for item in items:
        item["reporter"] = names.get(item["reporter_id"])
    return items


class ComplaintBody(BaseModel):
    target_type: str = Field(description="user | track | playlist | comment", example="user")
    target_id: str = Field(
        description="username for users, trackhash for tracks, id for playlists",
        max_length=200,
    )
    reason: str = Field(description=f"One of: {', '.join(REASONS)}", example="spam")
    details: str = Field("", description="Free text", max_length=2000)


@complaints_api.post("")
def create_complaint(body: ComplaintBody):
    """
    Report a user, track, playlist or comment. 409 if the caller already has
    an open complaint about the same object.
    """
    if "guest" in (current_user["roles"] or []):
        return _invalid("Guests cannot file complaints", "forbidden", 403)

    target_type = body.target_type.strip().lower()
    target_id = body.target_id.strip()
    reason = body.reason.strip().lower()

    if target_type not in TARGET_TYPES:
        return _invalid(f"target_type must be one of {', '.join(TARGET_TYPES)}",
                        "invalid_target_type")
    if not target_id:
        return _invalid("target_id is required")
    if reason not in REASONS:
        return _invalid(f"reason must be one of {', '.join(REASONS)}", "invalid_reason")
    if target_type == "user" and target_id == current_user["username"]:
        return _invalid("You cannot report yourself", "cannot_report_self")
    if not _target_exists(target_type, target_id):
        return _invalid("Target not found", "target_not_found", 404)

    with _complaints_lock:
        existing = ComplaintTable.find_pending(current_user["id"], target_type, target_id)
        if existing is not None:
            return {
                "msg": "You already have an open complaint about this",
                "error": "duplicate",
                "complaint": existing,
            }, 409

        complaint = ComplaintTable.create(
            current_user["id"], target_type, target_id, reason, body.details.strip()
        )

    bans.log.info("complaint #%s by %s about %s:%s (%s)", complaint["id"],
                  current_user["username"], target_type, target_id, reason)
    return complaint, 201


@complaints_api.get("/mine")
def my_complaints(query: PageQuery):
    """
    The caller's complaints with their status and resolution, newest first.
    """
    items, total = ComplaintTable.list(
        reporter_id=current_user["id"], limit=query.limit, offset=query.offset
    )
    return _page(items, total, query)


class AppealBody(BaseModel):
    username: str = Field("", description="Username of the banned account", max_length=200)
    email: str = Field("", description="...or its e-mail address", max_length=254)
    reason: str = Field(description="Why the ban should be lifted", max_length=2000)


@complaints_api.post("/appeal")
def appeal(body: AppealBody):
    """
    Appeal a ban. Works without a token (a banned account cannot log in).
    Always 202, whether or not the account exists or is banned; at most one
    pending appeal per account; 5 requests per hour per client address.
    """
    key = _client_key()
    wait = appeal_throttle.retry_after(key)
    if wait:
        res = jsonify({"msg": "Too many requests, try again later", "error": "throttled"})
        res.headers["Retry-After"] = str(wait)
        return res, 429
    appeal_throttle.fail(key)

    login = (body.email or body.username or "").strip()
    reason = (body.reason or "").strip()
    if not login or not reason:
        return _invalid("username (or email) and reason are required")

    user = find_user_by_email(login) if "@" in login else UserTable.get_by_username(login)

    if user is not None and bans.active_ban(user) is not None:
        with _complaints_lock:
            pending = ComplaintTable.find_pending(user.id, "user", user.username, "appeal")
            if pending is None:
                created = ComplaintTable.create(
                    user.id, "user", user.username, "appeal", reason, status="appeal"
                )
                bans.log.info("appeal #%s by banned user %s", created["id"], user.username)

    return APPEAL_ACCEPTED, 202


# ------------------------------------------------------------------ admin


class ComplaintsQuery(PageQuery):
    status: str = Field("", description="open | resolved | rejected | appeal; empty = all")


class ComplaintPath(BaseModel):
    complaint_id: int = Field(description="Complaint id")


class ResolveBody(BaseModel):
    action: str = Field(
        description="open complaints: ban | reject | dismiss; appeals: unban | reject | dismiss"
    )
    note: str = Field("", description="Resolution text (sent to the user)", max_length=2000)
    ban_until: UntilValue = Field(None, description="For action=ban; null = permanent")


@admin_api.get("/complaints")
@admin_required()
def list_complaints(query: ComplaintsQuery):
    """
    Complaints and appeals, newest first, filtered by ``status``.
    """
    status = query.status.strip().lower()
    if status and status not in COMPLAINT_STATUSES:
        return _invalid(f"status must be one of {', '.join(COMPLAINT_STATUSES)}",
                        "invalid_status")

    items, total = ComplaintTable.list(status or None, limit=query.limit, offset=query.offset)
    return _page(_with_reporters(items), total, query)


def _notify_reporter(complaint: dict[str, Any], status: str, note: str):
    reporter = UserTable.get_by_id(complaint["reporter_id"])
    if reporter is None:
        return
    outcome = {"resolved": "resolved", "rejected": "rejected"}[status]
    bans.notify_user(
        reporter,
        f"Your complaint #{complaint['id']} was {outcome}",
        f"Hi {reporter.username},\n\nyour complaint about "
        f"{complaint['target_type']} {complaint['target_id']} was reviewed and {outcome}."
        + (f"\n\nNote from the moderator: {note}" if note else "")
        + "\n",
    )


@admin_api.post("/complaints/<int:complaint_id>/resolve")
@admin_required()
def resolve_complaint(path: ComplaintPath, body: ResolveBody):
    """
    Decide a complaint or an appeal.

    - open complaint: ``ban`` (user targets only: bans the reported user,
      ``ban_until`` optional), ``reject`` (unfounded), ``dismiss`` (closed
      without action);
    - appeal: ``unban`` (lift the ban), ``reject``, ``dismiss``.

    The affected user (offender / appellant) is e-mailed when SMTP is set up;
    the reporter of a complaint gets the outcome as well.
    """
    actor = current_user["username"]
    action = body.action.strip().lower()
    note = body.note.strip()

    with _complaints_lock:
        complaint = ComplaintTable.get(path.complaint_id)
        if complaint is None:
            return _invalid("Complaint not found", "not_found", 404)

        allowed = ACTIONS.get(complaint["status"])
        if allowed is None:
            return {"msg": "Complaint is already closed", "error": "already_closed",
                    "complaint": complaint}, 409
        if action not in allowed:
            return _invalid(f"action must be one of {', '.join(allowed)}", "invalid_action")

        status = allowed[action]
        source = {"complaint": complaint["id"]}
        target = None
        if complaint["target_type"] == "user":
            target = UserTable.get_by_username(complaint["target_id"])

        result: dict[str, Any] = {}
        if action == "ban":
            if complaint["target_type"] != "user":
                return _invalid("Only users can be banned", "ban_not_applicable")
            if target is None:
                return _invalid("Reported user no longer exists", "target_not_found", 404)
            try:
                until = bans.parse_until(body.ban_until)
            except ValueError as e:
                return _invalid(str(e), "invalid_until")
            reason = note or f"complaint #{complaint['id']}: {complaint['reason']}"
            try:
                record = bans.ban_user(target, actor, reason, until, source)
            except bans.BanError as e:
                return e.response()
            result["ban"] = bans.describe(record)

        elif action == "unban" and target is not None:
            result["unbanned"] = bans.unban_user(target, actor, source)

        resolution = note or {
            "ban": "User banned",
            "unban": "Ban lifted",
            "reject": "Rejected",
            "dismiss": "Closed without action",
        }[action]
        ComplaintTable.close(complaint["id"], complaint["status"], status, action,
                             resolution, actor)

    bans.audit(actor, f"complaint_{action}", "complaint", str(complaint["id"]),
               {"target_type": complaint["target_type"],
                "target_id": complaint["target_id"], "note": note})

    if complaint["status"] == "appeal":
        if action != "unban" and target is not None:
            # unban_user already told the appellant the good news
            bans.notify_user(
                target,
                "Your ban appeal was reviewed",
                f"Hi {target.username},\n\nyour appeal was reviewed and rejected; "
                "the ban stays in place." + (f"\n\nNote: {note}" if note else "") + "\n",
            )
    else:
        _notify_reporter(complaint, status, note)

    return {"complaint": ComplaintTable.get(complaint["id"]), **result}
