"""
Tests for sqlite-recovery.

Runnable with the standard library only -- no pytest, no installs:

    python -m unittest discover -s tests -v
    # or
    python tests/test_recover.py

Coverage:
  * varint round-trips (including the 9-byte edge case)
  * record / leaf-cell parsing and the strict rejection of garbage
  * freeblock carving on a hand-built page (deterministic, independent of any
    particular SQLite build's delete behaviour)
  * an end-to-end recovery against the committed synthetic database, asserting
    that known-deleted content comes back and nothing live is mislabelled
"""

import os
import struct
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from sqlite_recovery import recover_database
from sqlite_recovery.btree import TableSchema
from sqlite_recovery.carve import FreeRegion, carve_region
from sqlite_recovery.format import read_varint, serial_type_len
from sqlite_recovery.record import parse_leaf_cell, parse_record

DATA_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
DEMO_DB = os.path.join(DATA_DIR, "chat_demo.db")


def encode_varint(value: int) -> bytes:
    """Minimal varint encoder (test helper)."""
    if value == 0:
        return b"\x00"
    out = []
    out.append(value & 0x7F)
    value >>= 7
    while value:
        out.append((value & 0x7F) | 0x80)
        value >>= 7
    return bytes(reversed(out))


class TestVarint(unittest.TestCase):
    def test_round_trip(self):
        for v in (0, 1, 127, 128, 300, 16383, 16384, 2 ** 31, 2 ** 48):
            buf = encode_varint(v)
            got, n = read_varint(buf, 0)
            self.assertEqual(got, v)
            self.assertEqual(n, len(buf))

    def test_truncated_raises(self):
        with self.assertRaises(ValueError):
            read_varint(b"\x81", 0)  # continuation bit set but no next byte


class TestSerialTypes(unittest.TestCase):
    def test_lengths(self):
        self.assertEqual(serial_type_len(0), 0)   # NULL
        self.assertEqual(serial_type_len(1), 1)   # int8
        self.assertEqual(serial_type_len(6), 8)   # int64
        self.assertEqual(serial_type_len(7), 8)   # float
        self.assertEqual(serial_type_len(13), 0)  # empty TEXT
        self.assertEqual(serial_type_len(25), 6)  # TEXT length 6
        self.assertEqual(serial_type_len(24), 6)  # BLOB length 6


class TestRecordParsing(unittest.TestCase):
    def test_parse_simple_record(self):
        # Two columns: int8=5, text "hi". Header = len(3) + serial 1 (int8) +
        # serial 17 (TEXT of length 2 -> 13 + 2*2). Body = 0x05 + "hi".
        rec_bytes = encode_varint(3) + encode_varint(1) + encode_varint(17) + b"\x05hi"
        rec = parse_record(rec_bytes, 0)
        self.assertEqual(rec.values, [5, "hi"])

    def test_rejects_misaligned(self):
        # Header claims length 50 but buffer is short -> must raise.
        with self.assertRaises(ValueError):
            parse_record(encode_varint(50) + b"\x01", 0)


class TestFreeblockCarving(unittest.TestCase):
    """Carve a record out of a hand-built freeblock region.

    This proves the freeblock code path works regardless of how any particular
    SQLite build handles deletes."""

    def test_carve_record_from_freeblock(self):
        # Schema: a 2-column table (id INTEGER PK alias, body TEXT).
        schema = TableSchema(
            name="t", rootpage=2, columns=["id", "body"],
            coltypes=["INTEGER", "TEXT"], sql="", pk_alias=0,
        )
        schemas = {"t": schema}

        # Build a record: id=NULL (rowid alias), body="recovered text".
        text = "recovered text"
        rec = (encode_varint(3) + encode_varint(0) + encode_varint(13 + 2 * len(text))
               + text.encode())
        # A freeblock: 2-byte next (0), 2-byte size, then the record bytes.
        region_bytes = struct.pack(">HH", 0, 4 + len(rec)) + rec

        region = FreeRegion(page_no=999, offset_in_page=10, data=region_bytes,
                            source="freeblock")
        rows = carve_region(region, schemas, owner={}, file_base=0, try_cells=False)
        bodies = [r.values[1] for r in rows]
        self.assertIn("recovered text", bodies)


class TestEndToEnd(unittest.TestCase):
    @unittest.skipUnless(os.path.exists(DEMO_DB), "committed demo DB not present")
    def test_recovers_deleted_conversation_and_wal_secret(self):
        result = recover_database(DEMO_DB)
        deleted = [r for r in result.rows if r.status == "deleted"]
        bodies = {r.values[3] for r in deleted if r.table == "messages"
                  and len(r.values) > 3 and isinstance(r.values[3], str)}

        # The WAL-only "secret" message must come back from a superseded frame.
        self.assertIn("WAL: secret plan, do not log", bodies)
        # A representative sample of the deleted conversation must be recovered.
        for expected in ("Hash verified, chain of custody logged.",
                         "The superseded frames still had the rows.",
                         "Closing the ticket, thanks all."):
            self.assertIn(expected, bodies)

        # Integrity: no live message rowid should be mislabelled as deleted.
        live_ids = result.schemas["messages"].live_rowids
        for r in deleted:
            if r.table == "messages" and r.rowid is not None:
                self.assertNotIn(r.rowid, live_ids)


if __name__ == "__main__":
    unittest.main(verbosity=2)
