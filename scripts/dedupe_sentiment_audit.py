#!/usr/bin/env python3
"""One-off cleanup: collapse duplicate ``sentiment_ingestion_audit`` rows.

Before the ``doc_key`` column existed, every cycle re-inserted the whole
``SENTIMENT_INGESTION_LOOKBACK_DAYS`` window, so the live table held about 45
copies of each document (docs/known_issues/sentiment_audit_duplicate_rows_2026_11.md).
New writes are now deduplicated by the UNIQUE ``doc_key`` index; this script
fixes the rows written before that.

What it does, per document (same ``HistoricalStore.sentiment_doc_key``, i.e.
same source, symbol, ``as_of``, author and text):

* keeps one row: the one that already has a ``doc_key`` if any, else the
  lowest ``ingest_id`` (the first time it was archived);
* never deletes a row that ``rag_indexed_docs`` references;
* deletes the other copies and stamps ``doc_key`` on the kept row.

Without ``--apply`` (the default) it is read-only and only reports counts.
``--apply`` deletes rows in one transaction. Stop the daemon first (or run it
between cycles) and keep a backup of the DB: the deletes cannot be undone.
``VACUUM`` is not run (it rewrites the whole file); run it yourself afterwards
if you want the disk space back.

Usage::

    python3 scripts/dedupe_sentiment_audit.py            # dry run: report only
    python3 scripts/dedupe_sentiment_audit.py --apply    # delete the copies
"""
from __future__ import annotations

import argparse
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Set

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

from data.historical_store import HistoricalStore  # noqa: E402

_CHUNK = 50_000


@dataclass
class DedupePlan:
    total_rows: int
    distinct_docs: int
    delete_ids: List[int]
    stamp: Dict[int, str]  # kept ingest_id -> doc_key to write
    kept_referenced_dupes: int  # extra copies kept because RAG references them


def _db_path() -> str:
    """The same SQLite file HistoricalStore() opens by default."""
    from db_config import resolve_database_url

    url = resolve_database_url()
    if "://" not in url:
        return url
    if not url.startswith("sqlite:///"):
        raise SystemExit(f"Only SQLite is supported (got {url.split(':', 1)[0]}).")
    return url[len("sqlite:///"):]


def build_plan(conn: sqlite3.Connection) -> DedupePlan:
    """Read the table and decide what to keep. Read-only."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sentiment_ingestion_audit)")}
    has_key = "doc_key" in cols
    try:
        referenced: Set[int] = {
            r[0] for r in conn.execute("SELECT ingest_id FROM rag_indexed_docs")
        }
    except sqlite3.OperationalError:
        referenced = set()

    groups: Dict[str, List[tuple]] = {}
    total = 0
    sql = (
        "SELECT ingest_id, symbol, source_name, as_of, author_handle, text_content, "
        + ("doc_key" if has_key else "NULL")
        + " FROM sentiment_ingestion_audit WHERE ingest_id > ? ORDER BY ingest_id LIMIT ?"
    )  # nosec B608 - fixed column list, no user input
    last = -1
    while True:
        rows = conn.execute(sql, (last, _CHUNK)).fetchall()
        if not rows:
            break
        for ingest_id, symbol, source, as_of, author, text, stored_key in rows:
            key = HistoricalStore.sentiment_doc_key(symbol, source, as_of, text, author)
            groups.setdefault(key, []).append((ingest_id, stored_key))
        total += len(rows)
        last = rows[-1][0]

    delete_ids: List[int] = []
    stamp: Dict[int, str] = {}
    kept_referenced = 0
    for key, members in groups.items():
        keyed = [m for m in members if m[1] is not None]
        keeper = keyed[0][0] if keyed else min(m[0] for m in members)
        for ingest_id, _stored in members:
            if ingest_id == keeper:
                continue
            if ingest_id in referenced:
                kept_referenced += 1
                continue
            delete_ids.append(ingest_id)
        if not keyed:
            stamp[keeper] = key
    return DedupePlan(total, len(groups), delete_ids, stamp, kept_referenced)


def apply_plan(conn: sqlite3.Connection, plan: DedupePlan) -> None:
    """Delete the copies and stamp doc_key on the kept rows, in one transaction."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sentiment_ingestion_audit)")}
    if "doc_key" not in cols:
        raise SystemExit(
            "sentiment_ingestion_audit has no doc_key column yet: start the daemon "
            "(or construct HistoricalStore()) once on the new code so the migration runs."
        )
    with conn:
        for i in range(0, len(plan.delete_ids), 900):
            chunk = plan.delete_ids[i:i + 900]
            conn.execute(
                f"DELETE FROM sentiment_ingestion_audit WHERE ingest_id IN ({','.join('?' * len(chunk))})",  # nosec B608
                chunk,
            )
        conn.executemany(
            "UPDATE sentiment_ingestion_audit SET doc_key = ? WHERE ingest_id = ?",
            [(key, ingest_id) for ingest_id, key in plan.stamp.items()],
        )


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="delete the duplicate rows")
    parser.add_argument("--db", help="SQLite path (default: HistoricalStore's DB)")
    args = parser.parse_args(argv)

    path = args.db or _db_path()
    uri = f"file:{path}" + ("" if args.apply else "?mode=ro")
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        plan = build_plan(conn)
        print(f"rows:                 {plan.total_rows:,}")
        print(f"distinct documents:   {plan.distinct_docs:,}")
        print(f"duplicate rows:       {len(plan.delete_ids):,}")
        print(f"kept (RAG-referenced): {plan.kept_referenced_dupes:,}")
        print(f"rows to stamp doc_key: {len(plan.stamp):,}")
        if not args.apply:
            print("Dry run: nothing changed. Re-run with --apply to delete the duplicates.")
            return 0
        apply_plan(conn, plan)
        print(f"Deleted {len(plan.delete_ids):,} duplicate rows.")
        return 0
    finally:
        conn.close()


if __name__ == "__main__":
    sys.exit(main())
