"""
Database cache for lyrics fetched from Yandex Music.

Used when the music library is read-only (the fetched lyrics cannot be saved
as a ``.lrc`` sidecar next to the file). The table is small: one row per track
that needed the online lookup. ``create_all_tables`` creates it, so existing
databases pick it up on the next start without a migration step.
"""

import time

from sqlalchemy import Integer, String, Text, delete, select

from swingmusic.db import Base
from swingmusic.db.engine import DbEngine
from sqlalchemy.orm import Mapped, mapped_column


class LyricsCacheTable(Base):
    __tablename__ = "lyrics_cache"

    id: Mapped[int] = mapped_column(init=False, primary_key=True)
    trackhash: Mapped[str] = mapped_column(String(), index=True, unique=True)
    lyrics: Mapped[str] = mapped_column(Text())
    source: Mapped[str] = mapped_column(String())
    updated_at: Mapped[int] = mapped_column(Integer())

    @classmethod
    def get(cls, trackhash: str) -> str | None:
        if not trackhash:
            return None

        try:
            with DbEngine.manager() as conn:
                row = conn.execute(
                    select(cls.lyrics).where(cls.trackhash == trackhash)
                ).fetchone()
        except Exception:  # missing table / locked db: lyrics are optional
            return None

        return row[0] if row else None

    @classmethod
    def put(cls, trackhash: str, lyrics: str, source: str = "yandex") -> bool:
        if not trackhash or not lyrics.strip():
            return False

        try:
            with DbEngine.manager(commit=True) as conn:
                conn.execute(delete(cls).where(cls.trackhash == trackhash))
                conn.execute(
                    cls.__table__.insert().values(
                        trackhash=trackhash,
                        lyrics=lyrics,
                        source=source,
                        updated_at=int(time.time()),
                    )
                )
        except Exception:
            return False

        return True

    @classmethod
    def remove(cls, trackhash: str) -> None:
        try:
            with DbEngine.manager(commit=True) as conn:
                conn.execute(delete(cls).where(cls.trackhash == trackhash))
        except Exception:
            pass


__all__ = ["LyricsCacheTable"]
