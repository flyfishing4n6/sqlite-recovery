"""
Command-line interface for sqlite-recovery.

    python -m sqlite_recovery recover messages.db
    python -m sqlite_recovery recover messages.db --format json -o recovered.json
    python -m sqlite_recovery recover messages.db --table messages --deleted-only

Output formats:
    table  -- human-readable summary (default)
    json   -- machine-readable, one object per recovered row
    csv    -- flat CSV (values joined; good for grep/spreadsheet triage)
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import sys

from . import recover_database
from .carve import RecoveredRow


def _row_to_dict(r: RecoveredRow) -> dict:
    # Bytes aren't JSON-serialisable; show a short hex preview instead.
    def clean(v):
        if isinstance(v, bytes):
            return {"_blob_hex": v[:64].hex(), "_blob_len": len(v)}
        return v

    named = None
    if r.columns and len(r.columns) == len(r.values):
        named = {c: clean(v) for c, v in zip(r.columns, r.values)}
    return {
        "table": r.table,
        "rowid": r.rowid,
        "status": r.status,
        "source": r.source,
        "page": r.page_no,
        "file_offset": r.file_offset,
        "values": [clean(v) for v in r.values],
        "named": named,
    }


def _print_table(rows: list[RecoveredRow], result) -> None:
    print(f"Database page size : {result.header.page_size}")
    print(f"Pages in file      : {result.header.page_count}")
    print(f"Freelist pages     : {result.header.freelist_pages}")
    print(f"WAL frames scanned : {result.wal_frames}")
    print()
    print("Tables (live):")
    for name, s in result.schemas.items():
        if name.startswith("sqlite_"):
            continue
        print(f"  {name:<20} {len(s.live_rowids):>5} live rows  "
              f"cols={s.columns}")
    print()

    deleted = [r for r in rows if r.status == "deleted"]
    print(f"Recovered {len(deleted)} deleted record(s) "
          f"({len(rows) - len(deleted)} live shadow(s) also seen):")
    print("-" * 78)
    for r in sorted(rows, key=lambda x: (x.table or "", x.rowid or 0)):
        tag = "DEL" if r.status == "deleted" else "live"
        rid = r.rowid if r.rowid is not None else "?"
        print(f"[{tag}] {r.table or '?'} rowid={rid} "
              f"src={r.source} pg={r.page_no} @0x{r.file_offset:x}")
        if r.columns and len(r.columns) == len(r.values):
            for c, v in zip(r.columns, r.values):
                preview = v.hex()[:48] if isinstance(v, bytes) else v
                print(f"        {c:<14}= {preview!r}")
        else:
            print(f"        values = {r.values!r}")
    print("-" * 78)


def cmd_recover(args) -> int:
    result = recover_database(args.db, wal_path=args.wal)
    rows = result.rows
    if args.table:
        rows = [r for r in rows if r.table == args.table]
    if args.deleted_only:
        rows = [r for r in rows if r.status == "deleted"]

    if args.format == "json":
        payload = json.dumps([_row_to_dict(r) for r in rows], indent=2)
        _emit(payload, args.output)
    elif args.format == "csv":
        buf = io.StringIO()
        w = csv.writer(buf)
        w.writerow(["table", "rowid", "status", "source", "page", "file_offset", "values"])
        for r in rows:
            vals = " | ".join("" if v is None else (v.hex() if isinstance(v, bytes) else str(v))
                              for v in r.values)
            w.writerow([r.table, r.rowid, r.status, r.source, r.page_no,
                        r.file_offset, vals])
        _emit(buf.getvalue(), args.output)
    else:
        _print_table(rows, result)
    return 0


def _emit(text: str, output: str | None) -> None:
    if output:
        with open(output, "w") as fh:
            fh.write(text)
        print(f"wrote {output}", file=sys.stderr)
    else:
        print(text)


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sqlite_recovery",
        description="Recover deleted records from SQLite databases.",
    )
    sub = p.add_subparsers(dest="command", required=True)

    rec = sub.add_parser("recover", help="recover deleted records")
    rec.add_argument("db", help="path to the SQLite database file")
    rec.add_argument("--wal", help="path to the -wal file (default: <db>-wal if present)")
    rec.add_argument("--format", choices=["table", "json", "csv"], default="table")
    rec.add_argument("-o", "--output", help="write output to this file instead of stdout")
    rec.add_argument("--table", help="only show rows attributed to this table")
    rec.add_argument("--deleted-only", action="store_true",
                     help="hide live-shadow rows; show only genuine deletions")
    rec.set_defaults(func=cmd_recover)
    return p


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
