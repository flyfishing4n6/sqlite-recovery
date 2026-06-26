"""
Low-level SQLite file-format primitives.

Everything in this module is a faithful (if compact) implementation of the
on-disk format documented at https://www.sqlite.org/fileformat2.html. Nothing
here depends on the `sqlite3` library reading the file for us -- the whole point
of a recovery tool is to parse the raw bytes ourselves, including bytes that the
live database engine considers "free" and would never hand back.

The pieces we need:

* varints           -- SQLite's variable-length big-endian integer encoding,
                       used for cell sizes, rowids, and record header values.
* serial types      -- the per-column type codes that prefix every record body.
* the 100-byte db header -- gives us the page size and the freelist layout.

References to "the spec" below point at sqlite.org/fileformat2.html section
numbers as of the SQLite 3.x format (format has been stable since 2004).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass


# ---------------------------------------------------------------------------
# Varints
# ---------------------------------------------------------------------------

def read_varint(buf: bytes, offset: int = 0) -> tuple[int, int]:
    """Decode a SQLite varint at ``offset``.

    Returns ``(value, num_bytes_consumed)``. A SQLite varint is 1-9 bytes,
    big-endian, where each of the first 8 bytes contributes its low 7 bits and
    the high bit signals "more bytes follow". A 9th byte, if present, contributes
    all 8 bits (the spec's one irregularity). See spec section 4.

    Raises ValueError if the buffer ends before the varint does -- callers that
    are carving untrusted regions rely on this to reject truncated garbage.
    """
    result = 0
    for i in range(9):
        if offset + i >= len(buf):
            raise ValueError("truncated varint")
        byte = buf[offset + i]
        if i == 8:
            # 9th byte: take all 8 bits, no continuation flag.
            result = (result << 8) | byte
            return result, 9
        result = (result << 7) | (byte & 0x7F)
        if not (byte & 0x80):
            return result, i + 1
    return result, 9


# ---------------------------------------------------------------------------
# Serial types (record column encodings)
# ---------------------------------------------------------------------------

# Fixed-width serial types -> byte length. Types >= 12 are variable length and
# handled separately (BLOB/TEXT). Types 8 and 9 are the constants 0 and 1 and
# occupy zero bytes in the body. See spec section 2.1 ("Record Format").
_FIXED_SERIAL_LEN = {0: 0, 1: 1, 2: 2, 3: 3, 4: 4, 5: 6, 6: 8, 7: 8, 8: 0, 9: 0}


def serial_type_len(serial: int) -> int:
    """Return the on-disk body length in bytes for a serial type code."""
    if serial in _FIXED_SERIAL_LEN:
        return _FIXED_SERIAL_LEN[serial]
    if serial >= 12:
        # Even -> BLOB of (n-12)/2 bytes; odd -> TEXT of (n-13)/2 bytes.
        return (serial - 12) // 2
    # 10 and 11 are reserved/internal and should never appear in a real record.
    raise ValueError(f"reserved serial type {serial}")


def decode_serial_value(serial: int, body: bytes):
    """Decode one column value given its serial type and the raw body slice.

    The slice ``body`` must already be the exact bytes for this column
    (length == ``serial_type_len(serial)``).
    """
    if serial == 0:
        return None
    if serial == 8:
        return 0
    if serial == 9:
        return 1
    if serial in (1, 2, 3, 4, 5, 6):
        # Big-endian, two's-complement signed integer of the stated width.
        return int.from_bytes(body, "big", signed=True)
    if serial == 7:
        return struct.unpack(">d", body)[0]
    if serial >= 12:
        if serial % 2 == 0:  # BLOB
            return bytes(body)
        # TEXT -- the spec says the encoding follows the database text encoding
        # (UTF-8 by default). We decode leniently because carved bytes may be
        # partially overwritten; "replace" keeps the readable prefix visible.
        return body.decode("utf-8", errors="replace")
    raise ValueError(f"reserved serial type {serial}")


# ---------------------------------------------------------------------------
# Database header
# ---------------------------------------------------------------------------

@dataclass
class DBHeader:
    """The fields of the 100-byte database header that matter for recovery."""

    page_size: int
    page_count: int          # header field 28: size of the db file in pages
    first_freelist_trunk: int  # header field 32: page # of first freelist trunk
    freelist_pages: int      # header field 36: total pages on the freelist
    text_encoding: int       # header field 56: 1=UTF-8, 2=UTF-16le, 3=UTF-16be

    @classmethod
    def parse(cls, data: bytes) -> "DBHeader":
        if data[:16] != b"SQLite format 3\x00":
            raise ValueError("not a SQLite 3 database (bad magic header string)")
        # Page size is a 2-byte big-endian value at offset 16. The special
        # value 1 means 65536 (won't fit in two bytes). Spec section 1.3.
        raw_page_size = struct.unpack(">H", data[16:18])[0]
        page_size = 65536 if raw_page_size == 1 else raw_page_size
        page_count = struct.unpack(">I", data[28:32])[0]
        first_freelist_trunk = struct.unpack(">I", data[32:36])[0]
        freelist_pages = struct.unpack(">I", data[36:40])[0]
        text_encoding = struct.unpack(">I", data[56:60])[0]
        return cls(
            page_size=page_size,
            page_count=page_count,
            first_freelist_trunk=first_freelist_trunk,
            freelist_pages=freelist_pages,
            text_encoding=text_encoding,
        )
