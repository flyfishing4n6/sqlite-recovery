"""
Walking the *live* b-tree.

Before we go digging through free space, we read the database the way the engine
does: walk the table b-trees to learn (a) the schema -- table names, rootpages,
and column names -- and (b) the set of rowids that are currently live in each
table. That second set is what lets the carver distinguish a genuinely deleted
row from a stale *copy* of a row that still exists (common in WAL frames and in
pages that were defragmented).

We only walk *table* b-trees (page types 0x05 interior / 0x0D leaf). Index
b-trees don't carry the row data we care about.
"""

from __future__ import annotations

import re
import struct
from dataclasses import dataclass, field

from .format import DBHeader
from .record import parse_leaf_cell

TABLE_INTERIOR = 0x05
TABLE_LEAF = 0x0D


def page_bytes(data: bytes, page_no: int, page_size: int) -> bytes:
    """Return the raw bytes of 1-indexed page ``page_no``."""
    start = (page_no - 1) * page_size
    return data[start:start + page_size]


def _page_header_offset(page_no: int) -> int:
    """Page 1 begins with the 100-byte db header, so its b-tree header is at
    offset 100; every other page's header is at offset 0."""
    return 100 if page_no == 1 else 0


@dataclass
class TableSchema:
    name: str
    rootpage: int
    columns: list[str]
    coltypes: list[str]  # declared types, parallel to `columns` ("" if none)
    sql: str
    # Index of the INTEGER PRIMARY KEY column, if any. Such a column is an alias
    # for the rowid: it is stored as NULL in the record body and its real value
    # is the cell's rowid. None if the table has no rowid-alias column.
    pk_alias: int | None = None
    live_rowids: set[int] = field(default_factory=set)


def _cell_pointers(page: bytes, hdr_off: int) -> tuple[int, list[int]]:
    """Return (page_type, [cell content offsets]) for a b-tree page."""
    page_type = page[hdr_off]
    num_cells = struct.unpack(">H", page[hdr_off + 3:hdr_off + 5])[0]
    # The cell-pointer array (2 bytes each) follows the 8-byte (leaf) or
    # 12-byte (interior) page header.
    ptr_array_off = hdr_off + (12 if page_type in (0x02, 0x05) else 8)
    pointers = [
        struct.unpack(">H", page[ptr_array_off + 2 * i:ptr_array_off + 2 * i + 2])[0]
        for i in range(num_cells)
    ]
    return page_type, pointers


def _walk_table_rowids(data: bytes, page_no: int, page_size: int,
                       seen_pages: set[int]) -> set[int]:
    """Recursively collect live rowids from a table b-tree rooted at page_no."""
    if page_no in seen_pages or page_no < 1:
        return set()
    seen_pages.add(page_no)
    page = page_bytes(data, page_no, page_size)
    if not page:
        return set()
    hdr_off = _page_header_offset(page_no)
    page_type, pointers = _cell_pointers(page, hdr_off)
    rowids: set[int] = set()

    if page_type == TABLE_LEAF:
        for ptr in pointers:
            try:
                cell = parse_leaf_cell(page, ptr)
                rowids.add(cell.rowid)
            except (ValueError, IndexError):
                continue
    elif page_type == TABLE_INTERIOR:
        # Interior cells: 4-byte left-child page number, then a varint key.
        for ptr in pointers:
            child = struct.unpack(">I", page[ptr:ptr + 4])[0]
            rowids |= _walk_table_rowids(data, child, page_size, seen_pages)
        # The rightmost child pointer lives in the page header (offset hdr+8).
        right = struct.unpack(">I", page[hdr_off + 8:hdr_off + 12])[0]
        rowids |= _walk_table_rowids(data, right, page_size, seen_pages)
    return rowids


_COL_RE = re.compile(r"\(([^)]*)\)", re.DOTALL)


def _columns_from_sql(sql: str) -> tuple[list[str], list[str], "int | None"]:
    """Best-effort (column-names, declared-types, pk_alias_index) from CREATE TABLE.

    This is intentionally simple: it grabs the first identifier of each
    comma-separated clause inside the outer parentheses (and the following type
    token), skipping table-level constraints (PRIMARY KEY(...), FOREIGN KEY(...),
    etc.). Good enough to label recovered columns and to drive type-affinity
    filtering in the carver.
    """
    m = _COL_RE.search(sql)
    if not m:
        return [], [], None
    cols: list[str] = []
    depth = 0
    current = ""
    for ch in m.group(1):
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth -= 1
        if ch == "," and depth == 0:
            cols.append(current.strip())
            current = ""
        else:
            current += ch
    if current.strip():
        cols.append(current.strip())

    names: list[str] = []
    types: list[str] = []
    pk_alias: int | None = None
    for clause in cols:
        token = clause.strip().strip('"').split()
        if not token:
            continue
        first = token[0].strip('"`[]')
        if first.upper() in ("PRIMARY", "UNIQUE", "CHECK", "FOREIGN", "CONSTRAINT"):
            continue
        # "INTEGER PRIMARY KEY" (exactly that type) makes this column a rowid
        # alias. Record its position so the carver can fill it from the rowid.
        if "INTEGER" in clause.upper() and "PRIMARY" in clause.upper() and "KEY" in clause.upper():
            pk_alias = len(names)
        names.append(first)
        # The declared type, if any, is the next token up to the first
        # constraint keyword. Good enough for affinity classification.
        decl = token[1] if len(token) > 1 else ""
        if decl.upper() in ("PRIMARY", "NOT", "NULL", "UNIQUE", "DEFAULT", "CHECK",
                            "REFERENCES", "COLLATE", "GENERATED", "AS"):
            decl = ""
        types.append(decl)
    return names, types, pk_alias


def read_schema(data: bytes, header: DBHeader) -> dict[str, TableSchema]:
    """Parse sqlite_master (always rooted at page 1) into a name->TableSchema map,
    populated with each table's live rowid set."""
    page1 = page_bytes(data, 1, header.page_size)
    _, pointers = _cell_pointers(page1, 100)
    schemas: dict[str, TableSchema] = {}
    for ptr in pointers:
        try:
            cell = parse_leaf_cell(page1, ptr)
        except (ValueError, IndexError):
            continue
        vals = cell.record.values
        # sqlite_master columns: type, name, tbl_name, rootpage, sql
        if len(vals) < 5 or vals[0] != "table":
            continue
        name, rootpage, sql = vals[1], vals[3], vals[4]
        if not isinstance(rootpage, int) or not isinstance(sql, str):
            continue
        col_names, col_types, pk_alias = _columns_from_sql(sql)
        schema = TableSchema(
            name=name,
            rootpage=rootpage,
            columns=col_names,
            coltypes=col_types,
            sql=sql,
            pk_alias=pk_alias,
        )
        schema.live_rowids = _walk_table_rowids(data, rootpage, header.page_size, set())
        schemas[name] = schema
    return schemas
