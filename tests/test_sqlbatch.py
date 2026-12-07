"""
Batched writes: a single batch of many tracks must not hit SQLite's
"too many SQL variables" limit (regression: the first full index of a real
library with ~2000 files failed on a multi-row INSERT of the whole batch).
"""

from tests.helpers.audio import write_mp3_with_id3
from swingmusic.db.libdata import TrackTable
from swingmusic.library.scanner import SQLAlchemyTrackDb, scan_library
from swingmusic.library.sqlbatch import PATH_BATCH, ROW_BATCH, delete_by_filepaths, insert_rows

pytest_plugins = ["tests.test_scanner"]


def test_batch_sizes_are_conservative():
    # 20 bound variables per track row
    assert ROW_BATCH * 20 <= 32_766
    assert PATH_BATCH <= 32_766


def test_upsert_and_delete_many_rows_in_one_call(env, db):
    """2500 rows in one upsert() then one delete() of all of them."""
    n = 2500
    items = [
        {
            "filepath": f"/tmp/does-not-exist/{i}.mp3",
            "title": f"t{i}",
            "album": "a",
            "albumartists": "a",
            "albumhash": "h",
            "artists": "a",
            "bitrate": 128,
            "duration": 1,
            "folder": "/tmp/does-not-exist",
            "last_mod": float(i),
            "track": i,
            "trackhash": f"hash{i}",
            "disc": 1,
            "date": 0,
            "copyright": "",
            "genres": "",
        }
        for i in range(n)
    ]
    store = SQLAlchemyTrackDb()
    store.upsert(items)
    assert db.count() == n

    # no duplicates after a second upsert of the same paths
    store.upsert(items)
    assert db.count() == n

    assert store.delete([item["filepath"] for item in items]) == n
    assert db.count() == 0


def test_full_scan_of_many_files_in_a_single_pass(env, db, fake_cover):
    """
    The startup/full index parses all files and writes them as one batch
    through ``lib.tagger.upsert_track_rows`` (and the scanner's store).
    """
    from swingmusic.lib import tagger

    n = 1200
    # physical files are not needed for the write path: feed rows directly
    rows = [
        {
            "filepath": str(env.music / f"bulk{i}.mp3"),
            "title": f"bulk {i}",
            "album": "Bulk",
            "albumartists": "Bulk Artist",
            "albumhash": "bulk",
            "artists": "Bulk Artist",
            "bitrate": 128,
            "duration": 1,
            "folder": str(env.music),
            "last_mod": float(i),
            "track": i,
            "trackhash": f"bulkhash{i}",
            "disc": 1,
            "date": 0,
            "copyright": "",
            "genres": "",
        }
        for i in range(n)
    ]
    tagger.upsert_track_rows(rows)
    assert TrackTable.count() == n
    tagger.upsert_track_rows(rows)  # idempotent
    assert TrackTable.count() == n


def test_helpers_are_row_bounded(env):
    from sqlalchemy import create_engine, Column, Integer, String
    from sqlalchemy.orm import DeclarativeBase

    class Base(DeclarativeBase):
        pass

    class Row(Base):
        __tablename__ = "row"
        id = Column(Integer, primary_key=True)
        filepath = Column(String, unique=True)

    engine = create_engine("sqlite://")
    Base.metadata.create_all(engine)
    n = 1234
    with engine.begin() as conn:
        insert_rows(conn, Row, [{"filepath": f"/r/{i}"} for i in range(n)])
        assert conn.exec_driver_sql("select count(*) from row").scalar() == n
        assert delete_by_filepaths(conn, Row, [f"/r/{i}" for i in range(n)]) == n
        assert conn.exec_driver_sql("select count(*) from row").scalar() == 0
    engine.dispose()


def test_scan_writes_read_files(env, db, fake_cover):
    # sanity: the real scan path still works after the batching refactor
    for i in range(3):
        write_mp3_with_id3(env.music / f"s{i}.mp3", title=f"S{i}", artist="A", album="B")
    result = scan_library()
    assert result.added == 3
    assert db.count() == 3
