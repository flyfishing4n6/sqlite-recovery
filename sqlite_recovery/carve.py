"""
The carving engine.

This is where deleted data actually comes back. SQLite never zeroes the bytes of
a row when you ``DELETE`` it (or even when a whole page is freed) -- it just
updates bookkeeping so the engine stops *referring* to those bytes. Until
something reuses the space, the original record sits there intact. We find it.

Two complementary techniques are used, and the order matters for *precision*:

A. Structured page recovery (high precision, gives rowids)
   When a whole page is freed onto the freelist, SQLite leaves the page body --
   including its old b-tree header and cell-pointer array -- untouched. The same
   is true of WAL frame images: each is a complete page snapshot. So for those
   pages we parse them exactly as the engine would parse a live b-tree leaf,
   walking the *old* cell-pointer array. That yields whole cells with correct
   rowids and essentially zero false positives.

B. Signature carving (recovers data the structured pass can't, no rowid)
   For free space *inside* an otherwise-live page -- the unallocated gap and the
   freeblock chain -- there is no surviving cell array to walk. There we slide
   through the bytes attempting to parse a record at each offset. To keep the
   false-positive rate low we (1) validate every candidate hard in record.py and
   (2) require each decoded value to satisfy the *type affinity* of the column it
   would occupy in a known table. Misaligned garbage almost never type-checks.

Every recovered row is then flagged ``deleted`` unless its rowid is currently
live in that table (a live rowid means we found a stale *copy*, not a deletion).
"""

from __future__ import annotations

import struct
from dataclasses import dataclass

from .btree import (
    TABLE_INTERIOR,
    TABLE_LEAF,
    _cell_pointers,
    _page_header_offset,
    page_bytes,
)
from .format import DBHeader
from .record import parse_leaf_cell, parse_record


@dataclass
class RecoveredRow:
    table: str | None
    rowid: int | None
    columns: list[str]
    values: list[object]
    source: str       # freelist-leaf | freelist-trunk-tail | unallocated | freeblock | wal-frame
    page_no: int
    file_offset: int  # absolute byte offset where the record/cell was found
    status: str       # "deleted" or "live-shadow"


# ---------------------------------------------------------------------------
# Type affinity -- the precision filter for signature carving
# ---------------------------------------------------------------------------

def _affinity(decl_type: str) -> str:
    """Map a declared column type to a coarse affinity class.

    Mirrors SQLite's affinity rules (spec section 3.1) but only as far as we need
    to reject obviously-wrong carves: integer-ish, text, real, or "any" (BLOB /
    untyped, which we don't constrain)."""
    t = decl_type.upper()
    if "INT" in t:
        return "int"
    if any(k in t for k in ("CHAR", "CLOB", "TEXT")):
        return "text"
    if "BLOB" in t or t == "":
        return "any"
    if any(k in t for k in ("REAL", "FLOA", "DOUB")):
        return "real"
    return "num"


def _value_ok(value, affinity: str) -> bool:
    """Does a decoded value fit a column's affinity? NULL always fits."""
    if value is None:
        return True
    if affinity == "any":
        return True
    if affinity == "text":
        return isinstance(value, str)
    if affinity in ("int", "num", "real"):
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return True


def _matches_schema(values: list[object], schema) -> bool:
    """True if a record's values are consistent with a table's column types."""
    if len(values) != len(schema.columns):
        return False
    affinities = [_affinity(t) for t in schema.coltypes] if schema.coltypes else []
    if len(affinities) != len(values):
        return True  # no type info -> fall back to column-count match only
    return all(_value_ok(v, a) for v, a in zip(values, affinities))


def _plausible(values: list[object]) -> bool:
    """Reject trivially-empty or junk records to keep the signal clean."""
    if not values or all(v is None for v in values):
        return False
    return any(
        (isinstance(v, str) and v.strip() != "")
        or (isinstance(v, bytes) and len(v) > 0)
        or (isinstance(v, int) and v not in (0, 1))
        for v in values
    )


def _attribute(values: list[object], schemas, hint: str | None):
    """Pick the most likely table for a record.

    If we know which live page the bytes came from (``hint``), trust that table
    when the record also type-checks against it. Otherwise choose among tables
    whose column count matches *and* whose affinities accept the values; an
    unambiguous single match wins."""
    if hint and hint in schemas and _matches_schema(values, schemas[hint]):
        s = schemas[hint]
        return s.name, s.columns
    matches = [s for s in schemas.values()
               if not s.name.startswith("sqlite_") and _matches_schema(values, s)]
    if len(matches) == 1:
        return matches[0].name, matches[0].columns
    return None, []


# ---------------------------------------------------------------------------
# Page ownership: which table does each live page belong to?
# ---------------------------------------------------------------------------

def _collect_table_pages(data: bytes, page_no: int, page_size: int,
                         owner: dict[int, str], table: str, seen: set[int]) -> None:
    if page_no in seen or page_no < 1:
        return
    seen.add(page_no)
    owner[page_no] = table
    page = page_bytes(data, page_no, page_size)
    if not page:
        return
    hdr_off = _page_header_offset(page_no)
    try:
        page_type, pointers = _cell_pointers(page, hdr_off)
    except (struct.error, IndexError):
        return
    if page_type == TABLE_INTERIOR:
        for ptr in pointers:
            child = struct.unpack(">I", page[ptr:ptr + 4])[0]
            _collect_table_pages(data, child, page_size, owner, table, seen)
        right = struct.unpack(">I", page[hdr_off + 8:hdr_off + 12])[0]
        _collect_table_pages(data, right, page_size, owner, table, seen)


def build_page_owner_map(data: bytes, schemas, header: DBHeader) -> dict[int, str]:
    """Map every live table page -> owning table name."""
    owner: dict[int, str] = {}
    for name, schema in schemas.items():
        _collect_table_pages(data, schema.rootpage, header.page_size, owner, name, set())
    return owner


# ---------------------------------------------------------------------------
# Technique A: structured page recovery
# ---------------------------------------------------------------------------

def extract_page_cells(page: bytes, page_no: int) -> list:
    """Parse a page image as a table-leaf b-tree page via its cell-pointer array.

    Used for freelist-leaf pages and WAL frame images, whose old cell arrays are
    intact. Returns a list of parse_leaf_cell results. Returns [] if the page is
    not a table-leaf (we don't structurally recover interior/index pages here)."""
    hdr_off = _page_header_offset(page_no)
    if len(page) <= hdr_off:
        return []
    if page[hdr_off] != TABLE_LEAF:
        return []
    try:
        _, pointers = _cell_pointers(page, hdr_off)
    except (struct.error, IndexError):
        return []
    cells = []
    for ptr in pointers:
        try:
            cells.append(parse_leaf_cell(page, ptr))
        except (ValueError, IndexError):
            continue
    return cells


def _row_from_cell(cell, schemas, owner_table, source, page_no, file_offset):
    if not _plausible(cell.record.values):
        return None
    table, cols = _attribute(cell.record.values, schemas, owner_table)
    if table is None:
        return None
    schema = schemas[table]
    values = list(cell.record.values)
    # An INTEGER PRIMARY KEY column is stored as NULL; its value is the rowid.
    # Reconstruct it so the recovered row reads the way a human expects.
    if schema.pk_alias is not None and 0 <= schema.pk_alias < len(values) \
            and values[schema.pk_alias] is None:
        values[schema.pk_alias] = cell.rowid
    live = cell.rowid in schema.live_rowids
    return RecoveredRow(
        table=table, rowid=cell.rowid, columns=cols, values=values,
        source=source, page_no=page_no, file_offset=file_offset,
        status="live-shadow" if live else "deleted",
    )


# ---------------------------------------------------------------------------
# Technique B: signature carving over a raw region
# ---------------------------------------------------------------------------

@dataclass
class FreeRegion:
    page_no: int
    offset_in_page: int
    data: bytes
    source: str


def freelist_regions(data: bytes, header: DBHeader):
    """Follow the freelist trunk chain, yielding (leaf_pages, trunk_tail_regions)."""
    ps = header.page_size
    leaves: list[int] = []
    tails: list[FreeRegion] = []
    trunk = header.first_freelist_trunk
    visited: set[int] = set()
    while trunk and trunk not in visited and trunk <= header.page_count:
        visited.add(trunk)
        page = page_bytes(data, trunk, ps)
        if len(page) < 8:
            break
        next_trunk = struct.unpack(">I", page[0:4])[0]
        leaf_count = struct.unpack(">I", page[4:8])[0]
        leaf_count = min(leaf_count, (ps - 8) // 4)
        tail_start = 8 + leaf_count * 4
        if tail_start < ps:
            tails.append(FreeRegion(trunk, tail_start, page[tail_start:], "freelist-trunk-tail"))
        for i in range(leaf_count):
            leaf_no = struct.unpack(">I", page[8 + 4 * i:12 + 4 * i])[0]
            if 1 <= leaf_no <= header.page_count:
                leaves.append(leaf_no)
        trunk = next_trunk
    return leaves, tails


def inpage_regions(data: bytes, header: DBHeader, owner: dict[int, str]) -> list[FreeRegion]:
    """Yield the unallocated gap and freeblock chain of every live table-leaf page."""
    regions: list[FreeRegion] = []
    ps = header.page_size
    for page_no in range(1, header.page_count + 1):
        if page_no not in owner:
            continue
        page = page_bytes(data, page_no, ps)
        if not page:
            continue
        hdr_off = _page_header_offset(page_no)
        try:
            page_type, pointers = _cell_pointers(page, hdr_off)
        except (struct.error, IndexError):
            continue
        if page_type != TABLE_LEAF:
            continue

        # (a) Unallocated gap between the cell-pointer array and cell content.
        ptr_array_end = hdr_off + 8 + 2 * len(pointers)
        content_start = struct.unpack(">H", page[hdr_off + 5:hdr_off + 7])[0] or 65536
        if ptr_array_end < content_start <= ps:
            regions.append(FreeRegion(page_no, ptr_array_end,
                                      page[ptr_array_end:content_start], "unallocated"))

        # (b) Freeblock chain (first freeblock at header offset 1-2).
        fb = struct.unpack(">H", page[hdr_off + 1:hdr_off + 3])[0]
        guard = 0
        while fb and 0 < fb < ps and guard < 1000:
            guard += 1
            if fb + 4 > ps:
                break
            nxt = struct.unpack(">H", page[fb:fb + 2])[0]
            size = struct.unpack(">H", page[fb + 2:fb + 4])[0]
            if size < 4 or fb + size > ps:
                break
            regions.append(FreeRegion(page_no, fb, page[fb:fb + size], "freeblock"))
            fb = nxt
    return regions


def carve_region(region: FreeRegion, schemas, owner: dict[int, str],
                 file_base: int, try_cells: bool) -> list[RecoveredRow]:
    """Signature-carve a raw free region.

    ``try_cells`` enables the full-cell strategy (payload-len + rowid + record),
    appropriate where the cell prefix may survive (unallocated gaps, trunk
    tails). Freeblocks overwrite the first 4 bytes of the freed cell, so there we
    carve bare records only. Both strategies require a type-affinity match."""
    out: list[RecoveredRow] = []
    buf = region.data
    hint = owner.get(region.page_no)
    i = 0
    while i < len(buf):
        # Strategy 1: full leaf cell (rowid recoverable).
        if try_cells:
            try:
                cell = parse_leaf_cell(buf, i)
                row = _row_from_cell(cell, schemas, hint, region.source,
                                     region.page_no, file_base + region.offset_in_page + i)
                if row is not None:
                    out.append(row)
                    i += cell.length
                    continue
            except (ValueError, IndexError):
                pass

        # Strategy 2: bare record (no rowid; for clobbered freeblock prefixes).
        try:
            rec = parse_record(buf, i)
            if len(rec.serials) >= 2 and _plausible(rec.values):
                table, cols = _attribute(rec.values, schemas, hint)
                if table is not None:
                    out.append(RecoveredRow(
                        table=table, rowid=None, columns=cols, values=rec.values,
                        source=region.source, page_no=region.page_no,
                        file_offset=file_base + region.offset_in_page + i,
                        status="deleted",
                    ))
                    i += rec.length  # skip the consumed record to avoid overlaps
                    continue
        except (ValueError, IndexError):
            pass
        i += 1
    return out


def _dedupe(rows: list[RecoveredRow]) -> list[RecoveredRow]:
    """Collapse identical recoveries found via multiple paths; prefer the row
    that carries a rowid (richer provenance)."""
    best: dict[tuple, RecoveredRow] = {}
    for r in rows:
        key = (r.table, tuple(repr(v) for v in r.values))
        prev = best.get(key)
        if prev is None or (prev.rowid is None and r.rowid is not None):
            best[key] = r
    return list(best.values())


def recover(data: bytes, schemas, wal_pages=None) -> list[RecoveredRow]:
    """Top-level recovery over a database image (and optional WAL page images)."""
    header = DBHeader.parse(data)
    owner = build_page_owner_map(data, schemas, header)
    ps = header.page_size
    rows: list[RecoveredRow] = []

    leaves, tails = freelist_regions(data, header)

    # A. Structured recovery of whole freed pages.
    for leaf_no in leaves:
        page = page_bytes(data, leaf_no, ps)
        file_base = (leaf_no - 1) * ps
        structured = extract_page_cells(page, leaf_no)
        if structured:
            for cell in structured:
                row = _row_from_cell(cell, schemas, None, "freelist-leaf", leaf_no,
                                     file_base + 0)
                if row is not None:
                    rows.append(row)
        else:
            # Old header was clobbered/not a table leaf -> fall back to carving.
            rows.extend(carve_region(FreeRegion(leaf_no, 0, page, "freelist-leaf"),
                                     schemas, owner, file_base, try_cells=True))

    # B. Signature carving of in-page free space and trunk tails.
    for region in tails + inpage_regions(data, header, owner):
        file_base = (region.page_no - 1) * ps
        try_cells = region.source != "freeblock"
        rows.extend(carve_region(region, schemas, owner, file_base, try_cells))

    # C. WAL frames: structured recovery of each page snapshot.
    if wal_pages:
        for page_no, image in wal_pages:
            for cell in extract_page_cells(image, page_no):
                row = _row_from_cell(cell, schemas, None, "wal-frame", page_no, 0)
                if row is not None:
                    rows.append(row)

    return _dedupe(rows)
