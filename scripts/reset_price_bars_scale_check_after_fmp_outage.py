"""
scripts/reset_price_bars_scale_check_after_fmp_outage.py
=========================================================
One-shot repair for the 2026-11-30 FMP outage (PR 1b, plan revision 3a item B1;
``docs/known_issues/price_bars_unmarked_fallback_frames_2026_12.md``).

**Dry run by default.** It deletes ``price_bars_scale_check`` rows only, never
a ``price_bars`` row, and only with ``--apply``.

Why
---
Before PR 1b, while FMP was refusing requests, the bars chain served yfinance
frames that ``HistoricalStore`` stored next to FMP rows. Some of those writes
covered a symbol's WHOLE stored span (a cold start, or a drift re-backfill the
fallback answered) and were recorded in ``price_bars_scale_check`` as "this
history is on the vendor's scale". The drift check only compares the freshly
fetched tail, so once FMP is back the deep check (which compares the whole
stored history) never runs for those symbols, and a yfinance-scale span deep
in their history is never found.

What it does
------------
1. Finds every symbol with a ``price_bars`` row whose ``fetched_at`` is at or
   after the outage start (``--since``, default ``2026-11-30T19:00Z``, the
   start the plan gives; check it against the first FMP 429 in
   ``investyo.log`` and pass the exact time if it differs).
   ``--fallback-only`` narrows that to symbols whose rows fetched since then
   include a non-``fmp`` source.
2. Prints the symbol count and the one-time cost: the next write-mode top-up of
   each symbol fetches its whole stored span (the store's own deep-check
   sizing, at 140 B per bar, up to about 0.66 MB a symbol) against the 500 MB
   per-day EOD cap.
3. With ``--apply``, deletes those symbols' ``price_bars_scale_check`` rows in
   one transaction. ``--apply`` is refused while the estimate exceeds the cap,
   unless ``--allow-over-cap``.

The next FMP top-up of each symbol then deep-checks its whole stored history and
replaces any mismatching span with one FMP fetch. Limits (documented in the
known-issues entry): rows within the drift tolerance keep yfinance OHLC/Volume
until the next re-adjustment; symbols no write-mode store tops up (readonly
stores, symbols that left the universe) are not repaired.

Usage::

    python scripts/reset_price_bars_scale_check_after_fmp_outage.py            # dry run
    python scripts/reset_price_bars_scale_check_after_fmp_outage.py --apply
    python scripts/reset_price_bars_scale_check_after_fmp_outage.py --since 2026-11-30T18:42:10Z

Offline: no vendor call is made. Exit codes: 0 done (or dry run), 1 ``--apply``
refused (over the cap), 2 bad arguments or a database error.
"""

from __future__ import annotations

import argparse
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

#: Outage start from the plan (revision 3a, B1): the first FMP 429 of the
#: 2026-11-30 outage. Pass ``--since`` with the exact log time if it differs.
DEFAULT_OUTAGE_START_UTC = "2026-11-30T19:00:00+00:00"
#: Bytes FMP sends per daily bar (measured: FMP API usage guide, section 3.2).
BYTES_PER_BAR = 140
#: The per-process-label daily cap on FMP EOD bytes (plan section 4.2, PR 2a),
#: used here only as the budget the estimate is compared against.
EOD_RUNAWAY_CAP_MB = 500.0
#: Label FMP-served rows carry (``FMPProvider.SOURCE``).
PRIMARY_SOURCE = "fmp"


def parse_since(text: str) -> datetime:
    """``text`` as a tz-aware UTC datetime; a naive value is read as UTC.
    Raises ``ValueError`` on an unreadable value."""
    raw = str(text).strip()
    if raw.endswith(("Z", "z")):
        raw = raw[:-1] + "+00:00"
    moment = datetime.fromisoformat(raw)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def fetched_at_utc(raw: Any) -> Optional[datetime]:
    """A stored ``price_bars.fetched_at`` as a UTC datetime (a naive value is
    UTC, as ``data.historical_store._bar_was_final`` reads it); None when
    unreadable."""
    try:
        return parse_since(str(raw))
    except (TypeError, ValueError):
        return None


def _connect(store):
    from db_config import get_dbapi_connection, session_scope

    return session_scope(store.Session), get_dbapi_connection


def select_symbols(store, since: datetime, *, fallback_only: bool = False) -> List[str]:
    """Symbols with a ``price_bars`` row fetched at or after *since* (with a
    non-``fmp`` source among those rows when *fallback_only*), sorted."""
    # String prefilter one day early (no stored UTC offset moves a time by a
    # day), then the exact comparison on the parsed instant.
    prefilter = (since - timedelta(days=1)).strftime("%Y-%m-%d")
    scope, dbapi = _connect(store)
    with scope as session:
        conn = dbapi(session.connection().connection)
        rows = conn.execute(
            "SELECT DISTINCT symbol, fetched_at, source FROM price_bars WHERE fetched_at >= ?",
            (prefilter,),
        ).fetchall()
    hits: Dict[str, bool] = {}
    for symbol, fetched_at, source in rows:
        moment = fetched_at_utc(fetched_at)
        if moment is None or moment < since:
            continue
        non_primary = str(source or "") != PRIMARY_SOURCE
        hits[symbol] = hits.get(symbol, False) or non_primary
    return sorted(s for s, non_primary in hits.items() if non_primary or not fallback_only)


def symbols_with_scale_check(store, symbols: Sequence[str]) -> List[str]:
    """The subset of *symbols* that has a ``price_bars_scale_check`` row."""
    if not symbols:
        return []
    scope, dbapi = _connect(store)
    found: set = set()
    with scope as session:
        conn = dbapi(session.connection().connection)
        for start in range(0, len(symbols), 500):
            chunk = list(symbols[start:start + 500])
            marks = ",".join("?" * len(chunk))
            found.update(
                r[0] for r in conn.execute(
                    f"SELECT symbol FROM price_bars_scale_check WHERE symbol IN ({marks})",  # nosec B608 - "?" placeholders only
                    chunk,
                ).fetchall()
            )
    return sorted(found)


def estimate_bars(store, symbols: Sequence[str]) -> Dict[str, int]:
    """Bars each symbol's deep check will request: the store's own sizing
    (``HistoricalStore._scale_check_bars``: its stored session span plus a
    margin, never below ``BARS_BACKFILL_DAYS``)."""
    import pandas as pd

    import data.historical_store as hs
    from settings import settings

    today = pd.Timestamp(hs._now_et().date())
    backfill = int(settings.BARS_BACKFILL_DAYS)
    return {s: int(store._scale_check_bars(s, today, backfill)) for s in symbols}


def delete_scale_checks(store, symbols: Sequence[str]) -> int:
    """Delete *symbols*' ``price_bars_scale_check`` rows in one transaction.
    Never touches ``price_bars``. Returns the number of rows deleted."""
    if not symbols:
        return 0
    scope, dbapi = _connect(store)
    deleted = 0
    with scope as session:
        conn = dbapi(session.connection().connection)
        for start in range(0, len(symbols), 500):
            chunk = list(symbols[start:start + 500])
            marks = ",".join("?" * len(chunk))
            cur = conn.execute(
                f"DELETE FROM price_bars_scale_check WHERE symbol IN ({marks})",  # nosec B608 - "?" placeholders only
                chunk,
            )
            deleted += int(cur.rowcount or 0)
    return deleted


def _mb(n_bytes: float) -> float:
    return n_bytes / 1_000_000.0


def run(
    store,
    *,
    since: datetime,
    apply: bool,
    fallback_only: bool = False,
    allow_over_cap: bool = False,
    out=print,
) -> int:
    """The whole flow on *store*; returns the exit code."""
    selected = select_symbols(store, since, fallback_only=fallback_only)
    checked = symbols_with_scale_check(store, selected)
    bars = estimate_bars(store, checked)
    total_bytes = sum(bars.values()) * BYTES_PER_BAR
    worst = max(bars.items(), key=lambda kv: kv[1]) if bars else None

    scope = "with a non-fmp row fetched" if fallback_only else "with price_bars rows fetched"
    out(f"Outage start (UTC): {since.isoformat()}")
    out(f"Symbols {scope} at/after it: {len(selected)}")
    out(f"  with a price_bars_scale_check row to delete: {len(checked)}")
    out(f"  already without one (deep-checked on their next top-up anyway): {len(selected) - len(checked)}")
    if worst is not None:
        out(
            f"Estimated one-time deep-check cost: {_mb(total_bytes):.2f} MB "
            f"({sum(bars.values())} bars x {BYTES_PER_BAR} B), largest {worst[0]} "
            f"{_mb(worst[1] * BYTES_PER_BAR):.2f} MB, against the "
            f"{EOD_RUNAWAY_CAP_MB:.0f} MB/day EOD cap."
        )
    if checked:
        out("Symbols: " + ", ".join(checked))

    over_cap = _mb(total_bytes) > EOD_RUNAWAY_CAP_MB
    if over_cap:
        out(
            f"WARNING: the estimate exceeds the {EOD_RUNAWAY_CAP_MB:.0f} MB/day cap; the "
            "deep checks would run in the same cycles. Narrow the set (--fallback-only, "
            "a later --since) or pass --allow-over-cap."
        )
    if not apply:
        out(
            f"DRY RUN: nothing deleted. Re-run with --apply to delete {len(checked)} "
            "price_bars_scale_check row(s); no price_bars row is ever deleted."
        )
        return 0
    if over_cap and not allow_over_cap:
        out("REFUSED: --apply over the cap needs --allow-over-cap. Nothing deleted.")
        return 1
    deleted = delete_scale_checks(store, checked)
    out(
        f"Deleted {deleted} price_bars_scale_check row(s); price_bars untouched. Each "
        "symbol's next FMP top-up deep-checks its whole stored history."
    )
    return 0


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--since", default=DEFAULT_OUTAGE_START_UTC,
        help=f"Outage start, ISO 8601 (naive = UTC). Default {DEFAULT_OUTAGE_START_UTC}.",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="Delete the scale-check rows. Without it the script only reports (dry run).",
    )
    parser.add_argument(
        "--fallback-only", action="store_true",
        help="Only symbols whose rows fetched since --since include a non-fmp source.",
    )
    parser.add_argument(
        "--allow-over-cap", action="store_true",
        help="Allow --apply when the estimate exceeds the 500 MB/day EOD cap.",
    )
    parser.add_argument(
        "--db", default=None,
        help="Database path or URL (default: the configured main database, via db_config).",
    )
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = _build_parser().parse_args(argv)
    try:
        since = parse_since(args.since)
    except ValueError as exc:
        print(f"ERROR: unreadable --since {args.since!r}: {exc}", file=sys.stderr)
        return 2
    try:
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=args.db) if args.db else HistoricalStore()
        return run(
            store, since=since, apply=args.apply,
            fallback_only=args.fallback_only, allow_over_cap=args.allow_over_cap,
        )
    except Exception as exc:  # noqa: BLE001 - one clear line and exit 2, never a traceback
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
