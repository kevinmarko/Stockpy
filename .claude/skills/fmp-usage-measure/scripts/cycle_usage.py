#!/usr/bin/env python3
"""Summarise FMP requests from the byte ledger for one window (read-only).

Run on the Mac from the live checkout root:

    .venv/bin/python .claude/skills/fmp-usage-measure/scripts/cycle_usage.py --last-cycle
    .venv/bin/python .claude/skills/fmp-usage-measure/scripts/cycle_usage.py \
        --start "2026-12-01 12:05" --end "2026-12-01 12:20"
    .venv/bin/python .claude/skills/fmp-usage-measure/scripts/cycle_usage.py --last-cycle \
        --compare "2026-12-01 12:05" "2026-12-01 12:20"

Times are US/Eastern wall-clock (what investyo.log prints). --last-cycle reads
the window from the log: from the "Daemon memory (after run" line before the
last one, plus 30 s, to the last one, plus 30 s. It assumes the last finished
cycle is the one you want: check the printed window.

Output: calls, KB and distinct symbols per endpoint (largest first), the
callers of the top endpoints, and symbols fetched more than once for the same
endpoint and date range (a possible double pull, or a legitimate retry: read
the callers before calling it a bug).

Reads only. It never calls FMP and never writes the ledger. Exit 0 ok, 2 when
the ledger or log is missing or the window is empty.
"""
from __future__ import annotations

import argparse
import re
import sqlite3
import sys
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ET = ZoneInfo("America/New_York")
LEDGER = Path.home() / ".stockpy_local" / "fmp_usage" / "ledger.db"
LOG = Path.home() / ".stockpy_local" / "logs" / "investyo.log"
AFTER_RUN = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d).*Daemon memory \(after run")


def _et(text: str) -> datetime:
    fmt = "%Y-%m-%d %H:%M:%S" if text.count(":") == 2 else "%Y-%m-%d %H:%M"
    return datetime.strptime(text, fmt).replace(tzinfo=ET)


def _last_cycle_window() -> tuple[datetime, datetime]:
    if not LOG.is_file():
        print(f"no log at {LOG}")
        sys.exit(2)
    stamps = [m.group(1) for line in LOG.read_text(errors="replace").splitlines()
              if (m := AFTER_RUN.match(line))]
    if len(stamps) < 2:
        print("fewer than two finished cycles in the log; pass --start/--end")
        sys.exit(2)
    pad = timedelta(seconds=30)
    return _et(stamps[-2]) + pad, _et(stamps[-1]) + pad


def _summary(con: sqlite3.Connection, start: datetime, end: datetime) -> dict[str, tuple[int, int, int]]:
    rows = con.execute(
        "SELECT path, COUNT(*), COALESCE(SUM(bytes),0), COUNT(DISTINCT symbol) FROM requests "
        "WHERE ts >= ? AND ts < ? GROUP BY path ORDER BY 3 DESC",
        (start.timestamp(), end.timestamp()),
    ).fetchall()
    return {r[0] or "?": (r[1], r[2], r[3]) for r in rows}


def _print_window(con: sqlite3.Connection, start: datetime, end: datetime, label: str) -> dict:
    s = _summary(con, start, end)
    calls = sum(v[0] for v in s.values())
    kb = sum(v[1] for v in s.values()) / 1024
    print(f"\n== {label}: {start:%Y-%m-%d %H:%M:%S} -> {end:%H:%M:%S} ET: {calls} calls, {kb:,.0f} KB")
    print(f"   {'endpoint':38} {'calls':>6} {'KB':>8} {'symbols':>7}")
    for path, (n, b, sy) in s.items():
        print(f"   {path[:38]:38} {n:>6} {b / 1024:>8,.0f} {sy:>7}")
    return s


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--last-cycle", action="store_true")
    ap.add_argument("--start")
    ap.add_argument("--end")
    ap.add_argument("--compare", nargs=2, metavar=("START", "END"), help="a baseline window (ET)")
    ap.add_argument("--top-callers", type=int, default=5, help="endpoints to list callers for")
    a = ap.parse_args()
    if a.last_cycle:
        start, end = _last_cycle_window()
    elif a.start and a.end:
        start, end = _et(a.start), _et(a.end)
    else:
        ap.error("pass --last-cycle or both --start and --end")
    if not LEDGER.is_file():
        print(f"no ledger at {LEDGER}")
        return 2
    con = sqlite3.connect(f"file:{LEDGER}?mode=ro", uri=True, timeout=10)
    cur = _print_window(con, start, end, "window")
    if not cur:
        print("   (no requests in this window: wrong window, or the ledger is not recording)")
        return 2
    lo, hi = start.timestamp(), end.timestamp()
    print("\n   callers of the largest endpoints:")
    for path in list(cur)[: a.top_callers]:
        for caller, n in con.execute(
            "SELECT COALESCE(caller,'(none)'), COUNT(*) FROM requests WHERE ts>=? AND ts<? AND path=? "
            "GROUP BY 1 ORDER BY 2 DESC LIMIT 4", (lo, hi, path)):
            print(f"   {path[:24]:24} {n:>5}  {caller}")
    dupes = con.execute(
        "SELECT path, symbol, COUNT(*) FROM requests WHERE ts>=? AND ts<? AND symbol IS NOT NULL "
        "GROUP BY path, symbol, from_date, to_date HAVING COUNT(*) > 1 ORDER BY 3 DESC LIMIT 15", (lo, hi)).fetchall()
    print(f"\n   same endpoint+symbol+range fetched more than once: {len(dupes)}{' (top 15)' if len(dupes) == 15 else ''}")
    for path, sym, n in dupes:
        print(f"   {path[:30]:30} {sym:10} x{n}")
    if a.compare:
        base = _print_window(con, _et(a.compare[0]), _et(a.compare[1]), "baseline")
        print(f"\n   {'endpoint':38} {'calls':>13} {'KB':>17}")
        for path in sorted(set(cur) | set(base), key=lambda p: -(base.get(p, (0, 0))[1])):
            c0, b0, _ = base.get(path, (0, 0, 0))
            c1, b1, _ = cur.get(path, (0, 0, 0))
            print(f"   {path[:38]:38} {c0:>5} -> {c1:<5} {b0 / 1024:>7,.0f} -> {b1 / 1024:<7,.0f}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
