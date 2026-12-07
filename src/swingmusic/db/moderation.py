"""
Moderation tables: complaints/appeals and the audit log of
bans/unbans/complaint decisions.

``create_all_tables`` creates them (``setup_sqlite`` also creates them with
``checkfirst`` for databases made by older versions), so no migration step is
needed and existing databases keep working.
"""

from __future__ import annotations

import time
from typing import Any

from sqlalchemy import JSON, Integer, String, Text, func, select, update
from sqlalchemy.orm import Mapped, mapped_column

from swingmusic.db import Base
from swingmusic.db.engine import DbEngine


class ModerationLogTable(Base):
    """Who did what to whom, and when. Append-only."""

    __tablename__ = "moderation_log"

    id: Mapped[int] = mapped_column(init=False, primary_key=True)
    at: Mapped[int] = mapped_column(Integer(), index=True)
    actor: Mapped[str] = mapped_column(String())
    action: Mapped[str] = mapped_column(String())
    target_type: Mapped[str] = mapped_column(String())
    target_id: Mapped[str] = mapped_column(String(), index=True)
    details: Mapped[dict[str, Any]] = mapped_column(JSON(), nullable=True, default=None)

    @staticmethod
    def _row(row) -> dict[str, Any]:
        return {
            "id": row.id,
            "at": row.at,
            "actor": row.actor,
            "action": row.action,
            "target_type": row.target_type,
            "target_id": row.target_id,
            "details": row.details or {},
        }

    @classmethod
    def add(
        cls,
        actor: str,
        action: str,
        target_type: str,
        target_id: str,
        details: dict[str, Any] | None = None,
    ):
        with DbEngine.manager(commit=True) as conn:
            conn.execute(
                cls.__table__.insert().values(
                    at=int(time.time()),
                    actor=actor,
                    action=action,
                    target_type=target_type,
                    target_id=str(target_id),
                    details=details or {},
                )
            )

    @classmethod
    def list(cls, limit: int = 50, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        with DbEngine.manager() as conn:
            rows = conn.execute(
                select(cls.__table__)
                .order_by(cls.id.desc())
                .limit(limit)
                .offset(offset)
            ).fetchall()
            total = conn.execute(select(func.count()).select_from(cls)).scalar() or 0
        return [cls._row(r) for r in rows], total


COMPLAINT_STATUSES = ("open", "resolved", "rejected", "appeal")
TARGET_TYPES = ("user", "track", "playlist", "comment")


class ComplaintTable(Base):
    """
    User reports (``status`` ``open``) and ban appeals (``status`` ``appeal``,
    ``target_type`` ``user``, ``target_id`` = the appellant). A decision moves
    them to ``resolved`` or ``rejected``.
    """

    __tablename__ = "complaints"

    id: Mapped[int] = mapped_column(init=False, primary_key=True)
    reporter_id: Mapped[int] = mapped_column(Integer(), index=True)
    target_type: Mapped[str] = mapped_column(String())
    target_id: Mapped[str] = mapped_column(String(), index=True)
    reason: Mapped[str] = mapped_column(String())
    details: Mapped[str] = mapped_column(Text(), default="")
    status: Mapped[str] = mapped_column(String(), index=True, default="open")
    created_at: Mapped[int] = mapped_column(Integer(), default=0)
    updated_at: Mapped[int] = mapped_column(Integer(), default=0)
    resolution: Mapped[str] = mapped_column(Text(), nullable=True, default=None)
    resolved_by: Mapped[str] = mapped_column(String(), nullable=True, default=None)
    action: Mapped[str] = mapped_column(String(), nullable=True, default=None)

    @staticmethod
    def _row(row) -> dict[str, Any]:
        return {
            "id": row.id,
            "reporter_id": row.reporter_id,
            "target_type": row.target_type,
            "target_id": row.target_id,
            "reason": row.reason,
            "details": row.details or "",
            "status": row.status,
            "created_at": row.created_at,
            "updated_at": row.updated_at,
            "resolution": row.resolution,
            "resolved_by": row.resolved_by,
            "action": row.action,
        }

    @classmethod
    def create(cls, reporter_id: int, target_type: str, target_id: str, reason: str,
               details: str = "", status: str = "open") -> dict[str, Any]:
        ts = int(time.time())
        with DbEngine.manager(commit=True) as conn:
            result = conn.execute(
                cls.__table__.insert().values(
                    reporter_id=reporter_id,
                    target_type=target_type,
                    target_id=str(target_id),
                    reason=reason,
                    details=details or "",
                    status=status,
                    created_at=ts,
                    updated_at=ts,
                )
            )
            new_id = result.inserted_primary_key[0]
        return cls.get(new_id)

    @classmethod
    def get(cls, complaint_id: int) -> dict[str, Any] | None:
        with DbEngine.manager() as conn:
            row = conn.execute(
                select(cls.__table__).where(cls.id == complaint_id)
            ).fetchone()
        return cls._row(row) if row else None

    @classmethod
    def find_pending(cls, reporter_id: int, target_type: str, target_id: str,
                     status: str = "open") -> dict[str, Any] | None:
        with DbEngine.manager() as conn:
            row = conn.execute(
                select(cls.__table__).where(
                    cls.reporter_id == reporter_id,
                    cls.target_type == target_type,
                    cls.target_id == str(target_id),
                    cls.status == status,
                )
            ).fetchone()
        return cls._row(row) if row else None

    @classmethod
    def list(cls, status: str | None = None, reporter_id: int | None = None,
             limit: int = 50, offset: int = 0) -> tuple[list[dict[str, Any]], int]:
        conditions = []
        if status:
            conditions.append(cls.status == status)
        if reporter_id is not None:
            conditions.append(cls.reporter_id == reporter_id)

        with DbEngine.manager() as conn:
            rows = conn.execute(
                select(cls.__table__)
                .where(*conditions)
                .order_by(cls.id.desc())
                .limit(limit)
                .offset(offset)
            ).fetchall()
            total = conn.execute(
                select(func.count()).select_from(cls).where(*conditions)
            ).scalar() or 0
        return [cls._row(r) for r in rows], total

    @classmethod
    def close(cls, complaint_id: int, from_status: str, status: str, action: str,
              resolution: str, resolved_by: str) -> bool:
        """
        Move a pending complaint to its final state. Only succeeds if it is
        still in ``from_status``, so two admins cannot decide it twice.
        """
        with DbEngine.manager(commit=True) as conn:
            result = conn.execute(
                update(cls)
                .where(cls.id == complaint_id, cls.status == from_status)
                .values(
                    status=status,
                    action=action,
                    resolution=resolution,
                    resolved_by=resolved_by,
                    updated_at=int(time.time()),
                )
            )
            return result.rowcount == 1


MODERATION_TABLES = (ModerationLogTable, ComplaintTable)


def ensure_tables():
    """Create the moderation tables in databases made by older versions."""
    for table in MODERATION_TABLES:
        table.__table__.create(DbEngine.engine, checkfirst=True)
