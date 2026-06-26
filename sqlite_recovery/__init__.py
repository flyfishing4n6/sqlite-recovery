"""
sqlite-recovery: recover deleted records from SQLite databases.

Public API:

    from sqlite_recovery import recover_database

    result = recover_database("messages.db")        # auto-detects messages.db-wal
    for row in result.rows:
        print(row.table, row.rowid, row.values)

The heavy lifting lives in the submodules:
    format  -- varints, serial types, db header
    record  -- record / leaf-cell parsing
    btree   -- live schema + live rowid discovery
    carve   -- the free-space carving engine
    wal     -- write-ahead log frame extraction
"""

from __future__ import annotations

import os
from dataclasses import dataclass

from .btree import TableSchema, read_schema
from .carve import RecoveredRow, recover
from .format import DBHeader
from .wal import parse_wal

__version__ = "0.1.0"

__all__ = [
    "recover_database",
    "RecoveryResult",
    "RecoveredRow",
    "TableSchema",
    "DBHeader",
]


@dataclass
class RecoveryResult:
    header: DBHeader
    schemas: dict[str, TableSchema]
    rows: list[RecoveredRow]
    wal_frames: int


def recover_database(db_path: str, wal_path: str | None = None) -> RecoveryResult:
    """Recover deleted records from the SQLite database at ``db_path``.

    If ``wal_path`` is omitted, ``<db_path>-wal`` is used automatically when it
    exists. The database file is read whole into memory -- recovery needs random
    access across the entire image, and forensic targets (app databases) are
    typically well under a few hundred MB.
    """
    with open(db_path, "rb") as fh:
        data = fh.read()
    header = DBHeader.parse(data)
    schemas = read_schema(data, header)

    if wal_path is None:
        candidate = db_path + "-wal"
        wal_path = candidate if os.path.exists(candidate) else None

    wal_pages = []
    if wal_path and os.path.exists(wal_path):
        with open(wal_path, "rb") as fh:
            wal_pages = parse_wal(fh.read())

    rows = recover(data, schemas, wal_pages=wal_pages)
    return RecoveryResult(
        header=header,
        schemas=schemas,
        rows=rows,
        wal_frames=len(wal_pages),
    )
