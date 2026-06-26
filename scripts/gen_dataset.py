#!/usr/bin/env python3
"""
Generate the synthetic test dataset used in the writeup.

This builds a small "chat app"-style SQLite database, then deletes records three
different ways so that the recovery tool can be demonstrated against all three
of its free-space sources:

  1. Single-row DELETEs from a busy table  -> freeblocks within live pages
  2. Dropping enough rows to free whole pages -> freelist pages
  3. Deletions that are committed in WAL mode  -> superseded WAL frames

EVERYTHING HERE IS SYNTHETIC. The names, message bodies, and timestamps are
invented in this script (see MESSAGES below). No real person, device, account,
or case is represented. The dataset is generated fresh on every run, so it is
freely shareable -- see DATA_PROVENANCE.md.

Usage:
    python scripts/gen_dataset.py [output_dir]
Defaults to writing into ./data/.
"""

from __future__ import annotations

import os
import sqlite3
import sys

# A deterministic, obviously-fictional message set. Written for this project.
CONTACTS = [
    (1, "Avery Stone", "+1-555-0101"),
    (2, "Blair Nguyen", "+1-555-0102"),
    (3, "Casey Ortiz", "+1-555-0103"),
    (4, "Drew Patel", "+1-555-0104"),
    (5, "Erin Vance", "+1-555-0105"),
    (6, "Frankie Liu", "+1-555-0106"),
]

# A pool of fictional chat lines. Obviously invented for this project; no real
# person, conversation, device, or case is represented. Messages are generated
# by cycling through this pool so the recovered rows read like a real (but
# entirely synthetic) conversation rather than meaningless padding.
MESSAGE_POOL = [
    "Are we still on for the demo tomorrow?",
    "Yep, 10am. I'll bring the test device.",
    "Did the disk image finish acquiring?",
    "Hash verified, chain of custody logged.",
    "Delete the scratch copy when you're done.",
    "Reminder: parser review at 3pm.",
    "Can you share the freelist notes?",
    "Sent them to the shared drive.",
    "Lunch at the new place by the lab?",
    "Can't today, writing up findings.",
    "No worries, rain check.",
    "Did you see the WAL behaviour I flagged?",
    "The superseded frames still had the rows.",
    "That's going straight in the report.",
    "Re-run the carve with the new signatures.",
    "Results look clean, no false positives.",
    "Approved the PR, nice work.",
    "Coffee before the standup?",
    "Closing the ticket, thanks all.",
    "Backup of the evidence drive is done.",
    "Timeline lines up with the logs.",
    "Let's sync after the review.",
    "Pushed the fix, please retest.",
    "Heading out, talk tomorrow.",
]


def build(out_dir: str, preserve_wal: bool = True) -> str:
    os.makedirs(out_dir, exist_ok=True)
    db_path = os.path.join(out_dir, "chat_demo.db")
    # Start clean so the run is reproducible.
    for suffix in ("", "-wal", "-shm"):
        try:
            os.remove(db_path + suffix)
        except FileNotFoundError:
            pass

    con = sqlite3.connect(db_path)
    con.execute("PRAGMA page_size=4096")
    con.execute("PRAGMA journal_mode=DELETE")  # build phase: simple rollback journal
    # Force secure_delete OFF so freed cell bytes are LEFT IN PLACE. Some SQLite
    # builds (notably macOS's system library) default to "fast" secure-delete,
    # which zeroes in-page freeblocks and would erase the freeblock-recovery
    # scenario. Turning it off makes the dataset behave identically everywhere --
    # and modelling a device that does NOT secure-delete is the realistic case
    # for the bulk of mobile apps this tool targets.
    con.execute("PRAGMA secure_delete=OFF")
    con.execute("""
        CREATE TABLE contacts (
            id      INTEGER PRIMARY KEY,
            name    TEXT NOT NULL,
            phone   TEXT
        )""")
    con.execute("""
        CREATE TABLE messages (
            id          INTEGER PRIMARY KEY,
            thread_id   INTEGER NOT NULL,
            sender_id   INTEGER NOT NULL,
            body        TEXT NOT NULL,
            ts          INTEGER NOT NULL,
            is_read     INTEGER DEFAULT 0
        )""")
    con.executemany("INSERT INTO contacts VALUES (?,?,?)", CONTACTS)

    # Generate ~130 messages across 4 threads by cycling the pool. Each row gets
    # a unique timestamp so recovered rows are individually distinguishable.
    TOTAL = 130
    for i in range(1, TOTAL + 1):
        body = MESSAGE_POOL[(i - 1) % len(MESSAGE_POOL)]
        thread = ((i - 1) % 4) + 1
        sender = ((i - 1) % len(CONTACTS)) + 1
        ts = 1_700_000_000 + i * 37  # fake but monotonic unix-style timestamps
        con.execute("INSERT INTO messages VALUES (?,?,?,?,?,?)",
                    (i, thread, sender, body, ts, 1))
    con.commit()

    # --- Deletion scenario 1: a deleted conversation -> whole freelist pages ----
    # Simulate a user clearing a long conversation: delete a contiguous block of
    # ~100 messages. This empties several leaf pages, which are released to the
    # freelist with their (readable) contents intact -- the high-yield case.
    # Done first because a bulk delete rebalances the b-tree and rewrites pages.
    con.execute("DELETE FROM messages WHERE id BETWEEN 21 AND 120")
    con.commit()

    # --- Deletion scenario 2: single-row deletes -> freeblocks -----------------
    # Delete two contacts. The contacts table is a single leaf page that the bulk
    # message-delete above never touches, so deleting from it does NOT trigger a
    # b-tree rebalance/defragment -- the freed cells simply become freeblocks and
    # their bodies (names, phone numbers) stay intact on the page. This is the
    # textbook "deleted a contact" case for in-page freeblock recovery.
    for rid in (2, 4):
        con.execute("DELETE FROM contacts WHERE id=?", (rid,))
    con.commit()

    # --- Deletion scenario 3: WAL-mode delete -> superseded frames -------------
    # WAL-mode writes go to the -wal sidecar, NOT the main db file, so they don't
    # disturb the freeblocks created above.
    con.execute("PRAGMA journal_mode=WAL")
    con.execute("INSERT INTO messages VALUES (300,1,1,'WAL: secret plan, do not log',5000,0)")
    con.commit()
    # Delete it again WITHOUT checkpointing: the row lives on in a WAL frame.
    con.execute("DELETE FROM messages WHERE id=300")
    con.commit()

    wal = db_path + "-wal"
    if preserve_wal:
        # Closing the last connection cleanly makes SQLite checkpoint the WAL
        # into the main file and delete the -wal -- which would erase our
        # superseded-frame scenario. A real acquisition of a *running* device
        # captures the live -wal alongside the db, so we reproduce that by
        # terminating the process without a clean close. The data committed to
        # the WAL is durable; only the auto-checkpoint is skipped.
        print(f"Built {db_path}")
        print(f"  main db : {os.path.getsize(db_path):>8} bytes")
        if os.path.exists(wal):
            print(f"  wal     : {os.path.getsize(wal):>8} bytes "
                  f"(preserved; not checkpointed)")
        sys.stdout.flush()
        os._exit(0)  # hard exit -> no checkpoint-on-close

    con.close()
    print(f"Built {db_path}")
    print(f"  main db : {os.path.getsize(db_path):>8} bytes")
    if os.path.exists(wal):
        print(f"  wal     : {os.path.getsize(wal):>8} bytes")
    return db_path


if __name__ == "__main__":
    out = sys.argv[1] if len(sys.argv) > 1 else os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data")
    build(out)
