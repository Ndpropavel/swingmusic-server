"""
Batched SQLite writes.

SQLite rejects statements with more variables than its limit (32,766 on the
builds SQLAlchemy ships, 999 on some older ones): a multi-row INSERT or an
``IN (...)`` delete over a few thousand tracks fails with
``too many SQL variables``. Every batch here is split by a conservative row
count so large libraries index fine in one scan.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Sequence
from typing import Any

# 20 columns per track row -> 500 rows = 10,000 bound variables, below the
# lowest common SQLite limit and far below the modern one.
ROW_BATCH = 500
PATH_BATCH = 500


def chunks(items: Sequence[Any], size: int) -> Iterator[Sequence[Any]]:
    for start in range(0, len(items), size):
        yield items[start : start + size]


def delete_by_filepaths(conn, table, filepaths: Iterable[str]) -> int:
    """Deletes ``table`` rows whose filepath is in ``filepaths``; returns the count."""
    from sqlalchemy import delete

    paths = list(filepaths)
    deleted = 0
    for batch in chunks(paths, PATH_BATCH):
        result = conn.execute(delete(table).where(table.filepath.in_(batch)))
        deleted += int(result.rowcount or 0)
    return deleted


def insert_rows(conn, table, rows: Sequence[dict[str, Any]], batch: int = ROW_BATCH) -> None:
    """
    Inserts dict rows into ``table`` in bounded batches.

    A row without an ``id`` gets one from an explicit sequence instead of
    SQLite's ``max(id) + 1``: a client request holding an open read snapshot
    makes the database reuse the id of the row that was just replaced, while
    the in-memory stores still use the old id (duplicate-track lookups point
    at the wrong file after a re-scan).
    """
    from sqlalchemy import func, insert, select

    rows = [dict(row) for row in rows]
    if any("id" not in row or row.get("id") is None for row in rows):
        current_max = conn.execute(select(func.max(table.id))).scalar() or 0
        next_id = current_max + 1
        for row in rows:
            if row.get("id") is None:
                row["id"] = next_id
                next_id += 1

    for part in chunks(rows, batch):
        conn.execute(insert(table).values(part))


__all__ = ["ROW_BATCH", "PATH_BATCH", "chunks", "delete_by_filepaths", "insert_rows"]
