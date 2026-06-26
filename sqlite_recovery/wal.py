"""
Write-Ahead Log (-wal) parsing.

When a database is in WAL mode, committed-but-not-yet-checkpointed changes live
in a sidecar ``<db>-wal`` file as a series of *frames*. Each frame is a full
copy of one database page as it looked at some point in time. That makes the WAL
a goldmine for recovery: a page that the main database has since rewritten (or
whose rows were deleted) often still exists, intact, in an older WAL frame.

Format (spec section 4.1):

* 32-byte WAL header: magic, format version, page size, checkpoint seq, salts.
* Each frame: 24-byte frame header (page number, db-size-after-commit, two
  salt values, a checksum) followed by one page-sized page image.

We don't verify checksums or replay the log; for recovery we *want* every frame
image, including superseded ones, so we simply slice them all out.
"""

from __future__ import annotations

import struct

WAL_MAGIC = (0x377F0682, 0x377F0683)  # big-endian magic, low bit = checksum endianness


def parse_wal(wal_data: bytes) -> list[tuple[int, bytes]]:
    """Return a list of (page_number, page_image_bytes) for every WAL frame.

    Frames are returned in file order (oldest first). Duplicate page numbers are
    expected and kept -- different versions of the same page are exactly what we
    want to mine.
    """
    if len(wal_data) < 32:
        return []
    magic, version, page_size, _seq, _s1, _s2 = struct.unpack(">IIIIII", wal_data[:24])
    if magic not in WAL_MAGIC:
        raise ValueError("not a SQLite WAL file (bad magic)")
    if page_size == 1:
        page_size = 65536

    frames: list[tuple[int, bytes]] = []
    offset = 32
    frame_size = 24 + page_size
    while offset + frame_size <= len(wal_data):
        page_no = struct.unpack(">I", wal_data[offset:offset + 4])[0]
        image = wal_data[offset + 24:offset + 24 + page_size]
        frames.append((page_no, image))
        offset += frame_size
    return frames
