# sqlite-recovery

Recover **deleted records** from SQLite databases — the kind of recovery that
underpins almost all mobile-app forensics, since messages, call logs, browser
history, and app state nearly all live in SQLite.

When a row is `DELETE`d (or a whole page is freed), SQLite does **not** erase the
bytes — it only updates its bookkeeping so the engine stops referencing them.
Until the space is reused, the original record survives. This tool reads the raw
database file (and its write-ahead log) and reconstructs those records.

It is written in **pure Python standard library** — no third-party packages, no
install required to run it.

## What it recovers

| Source | What it is | Technique |
| --- | --- | --- |
| **Freelist pages** | Whole pages freed by bulk deletes; old b-tree page (header + cell array) left intact | Structured re-parse of the old cell array → clean rows **with rowids** |
| **Write-ahead log (`-wal`)** | Each WAL frame is a full page snapshot; superseded frames hold pre-deletion versions | Structured parse of each frame image |
| **Freeblock chains** | A single deleted cell, linked into a page's freeblock list; first 4 bytes overwritten, body intact | Signature carving of the record body (no rowid) |
| **In-page unallocated** | The gap between the cell-pointer array and the cell content area | Signature carving |

Recovered rows are flagged **`deleted`** unless their rowid is still live in the
table, in which case they're flagged **`live-shadow`** (a stale *copy*, not a
deletion) — so you never mistake a leftover duplicate for evidence of deletion.

## Install / run

No install needed:

```bash
python -m sqlite_recovery recover path/to/app.db
```

Optionally install it for a `sqlite-recovery` command (still zero dependencies):

```bash
pip install -e .
sqlite-recovery recover path/to/app.db
```

The `-wal` file next to the database is picked up automatically if present.

## Usage

```bash
# Human-readable summary
python -m sqlite_recovery recover app.db

# Only genuine deletions, as JSON
python -m sqlite_recovery recover app.db --deleted-only --format json -o out.json

# One table, as CSV for spreadsheet triage
python -m sqlite_recovery recover app.db --table messages --format csv -o messages.csv
```

Options: `--wal PATH`, `--format {table,json,csv}`, `-o/--output FILE`,
`--table NAME`, `--deleted-only`.

## Try it on the included demo

A small synthetic database is committed under `data/` (see
[DATA_PROVENANCE.md](DATA_PROVENANCE.md)). Regenerate it any time:

```bash
python scripts/gen_dataset.py        # writes data/chat_demo.db (+ -wal)
python -m sqlite_recovery recover data/chat_demo.db --deleted-only
```

The committed `data/recovered_report.txt` is the captured output of a real run.

## How it works (short version)

1. Parse the 100-byte database header → page size, freelist location, encoding.
2. Walk the live table b-trees to learn the schema (table names, columns,
   declared types, the `INTEGER PRIMARY KEY` rowid-alias column) and the set of
   **live rowids** per table.
3. Recover whole freed pages and WAL frames by re-parsing their intact cell
   arrays; carve in-page free space (freeblocks, unallocated gaps) record by
   record.
4. Validate every candidate hard (header/serial-type consistency) and require
   each value to satisfy its column's **type affinity** — this is what keeps the
   false-positive rate low when carving raw bytes.
5. De-duplicate, reconstruct `INTEGER PRIMARY KEY` values from the rowid, and
   flag `deleted` vs `live-shadow`.

Code map: `format.py` (varints, serial types, header) · `record.py` (record /
cell parsing) · `btree.py` (live schema + rowids) · `carve.py` (recovery
engine) · `wal.py` (WAL frames) · `cli.py` (CLI).

## Tests

Standard library only:

```bash
python -m unittest discover -s tests -v
```

## Scope & limitations (honest notes)

- Targets ordinary **table b-trees**; index b-trees and overflow-page chains are
  intentionally not followed through free space (unreliable to carve).
- Freeblock/in-page recovery is inherently volatile: subsequent writes and
  b-tree **compaction** overwrite freed cell content. The included demo shows
  this directly — two deleted contacts were compacted away and are *not*
  recovered, and the tool correctly does not invent them.
- Type-affinity filtering trades a little recall for much higher precision; a
  column declared `TEXT` that legitimately held an integer could be skipped.

## License

MIT — see [LICENSE](LICENSE).
