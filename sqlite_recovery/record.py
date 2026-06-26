"""
Parsing of SQLite *records* and *table-leaf cells*.

A "record" (a.k.a. the payload) is how SQLite serialises one row: a header that
lists the serial type of every column, followed by the column values in order.
A "table-leaf cell" wraps a record with a payload length and a rowid -- that's
the unit stored in the cells of an ordinary table b-tree leaf page.

We need two operations:

* parse_record  -- decode a record we already know the bounds of.
* parse_leaf_cell -- decode a full cell (length + rowid + record).

Both are written to be *defensive*: when we point them at carved bytes from
free space, most offsets are garbage, so anything inconsistent must raise rather
than return nonsense. The strictness here is what keeps the false-positive rate
of the carver low.
"""

from __future__ import annotations

from dataclasses import dataclass

from .format import decode_serial_value, read_varint, serial_type_len


@dataclass
class Record:
    serials: list[int]
    values: list[object]
    length: int  # total bytes consumed by the record (header + body)


def parse_record(buf: bytes, offset: int, max_len: int | None = None) -> Record:
    """Parse a SQLite record starting at ``offset``.

    ``max_len`` bounds how many bytes the record is allowed to occupy; for a
    real cell this is the declared payload length, which lets us verify the
    record body lines up exactly with the cell. Raises ValueError on any
    inconsistency.
    """
    header_len, n = read_varint(buf, offset)
    if header_len < 1:
        raise ValueError("record header length < 1")
    header_end = offset + header_len
    if header_end > len(buf):
        raise ValueError("record header runs past end of buffer")
    if max_len is not None and header_len > max_len:
        raise ValueError("record header longer than declared payload")

    # Read serial type codes until we've consumed exactly the header.
    serials: list[int] = []
    pos = offset + n
    while pos < header_end:
        serial, sn = read_varint(buf, pos)
        serials.append(serial)
        pos += sn
    if pos != header_end:
        # A serial-type varint straddled the header boundary -> not a real
        # record. This single check rejects the large majority of false hits.
        raise ValueError("serial types do not align with header length")

    # Decode the body values.
    values: list[object] = []
    body_pos = header_end
    for serial in serials:
        slen = serial_type_len(serial)
        if body_pos + slen > len(buf):
            raise ValueError("record body runs past end of buffer")
        if max_len is not None and (body_pos + slen) - offset > max_len:
            raise ValueError("record body longer than declared payload")
        values.append(decode_serial_value(serial, buf[body_pos:body_pos + slen]))
        body_pos += slen

    total = body_pos - offset
    if max_len is not None and total != max_len:
        raise ValueError("record length does not match declared payload")
    return Record(serials=serials, values=values, length=total)


@dataclass
class LeafCell:
    rowid: int
    record: Record
    length: int  # total cell length including the size/rowid varints


def parse_leaf_cell(buf: bytes, offset: int) -> LeafCell:
    """Parse a table b-tree leaf cell at ``offset``.

    Layout (no-overflow case): varint payload-length, varint rowid, then the
    record payload. We deliberately do *not* handle overflow pages here: a cell
    large enough to overflow is rare for the chat/message rows this tool targets,
    and following overflow chains through free space is unreliable anyway. Such
    cells are simply rejected (raise), which is the safe behaviour for carving.
    """
    payload_len, n1 = read_varint(buf, offset)
    if payload_len < 2:
        raise ValueError("implausible payload length")
    rowid, n2 = read_varint(buf, offset + n1)
    rec_start = offset + n1 + n2
    record = parse_record(buf, rec_start, max_len=payload_len)
    return LeafCell(rowid=rowid, record=record, length=n1 + n2 + record.length)
