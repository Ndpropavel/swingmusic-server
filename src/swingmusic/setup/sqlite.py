"""
Module to setup Sqlite databases and tables.
Applies migrations.
"""

from sqlalchemy import create_engine
from swingmusic.settings import Paths
from swingmusic.db.engine import DbEngine
from swingmusic.db import create_all_tables


def setup_sqlite():
    """
    Create Sqlite databases and tables.
    """
    DbEngine._engine = create_engine(
        f"sqlite+pysqlite:///{Paths().app_db_path}",
        echo=False,
        max_overflow=20,
        pool_size=10,
    )

    create_all_tables()

    # new tables added by this fork, for databases created by older versions
    from swingmusic.db.lyricscache import LyricsCacheTable

    LyricsCacheTable.__table__.create(DbEngine.engine, checkfirst=True)

    from swingmusic.db.moderation import ensure_tables as ensure_moderation_tables

    ensure_moderation_tables()

    from swingmusic.library.scanner import ensure_filepath_unique_index

    # one row per audio file, even in databases created by older versions
    # (duplicates are cleaned up by the first scan as well)
    try:
        ensure_filepath_unique_index()
    except Exception:  # pragma: no cover - a legacy db with duplicate rows
        import logging

        logging.getLogger(__name__).warning(
            "could not create the filepath unique index; the next scan will clean up"
        )
