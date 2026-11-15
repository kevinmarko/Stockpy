"""
scripts/audit_synthetic_data_leftovers.py
=========================================
READ-ONLY report of what synthetic (``MockDataEngine``) cycles and leaked
test runs may have left in the live data, from before the synthetic-data gate
(PRs #1142 and #1149) and the cap-audit test isolation (#1149) existed.

It never writes: the database is opened with SQLite's ``mode=ro`` and log
files are only read. It deletes and repairs nothing; each section says what
it found and how sure it is, so the operator can decide.

Sections
--------
1. **Daemon start lines.** Every ``OrchestratorDaemon started: engines warm,
   data_engine=...`` line in the log files under ``OUTPUT_DIR``, the repo's
   ``output/`` and ``LOCAL_DATA_ROOT/logs``. ``data_engine=MockDataEngine``
   means that daemon ran every cycle on synthetic data.

2. **Forecast ledger actuals stamped with the synthetic price.** Before #1149,
   a synthetic cycle's ``ForecastTracker.update_actuals`` could resolve a REAL
   past forecast's due date to the synthetic close and store it as that
   forecast's realized ``actual_price``. ``MockDataEngine`` closes are exactly
   ``10.0`` (``preset_prices``), so the signature is ``actual_price == 10.0``.
   A row whose ``forecast_price`` is far from $10 (outside x0.5..x2) is
   reported as **near-certain**; one whose forecast is itself near $10 is
   **ambiguous** (a real stock can close at $10.00). The existing
   ``scripts/clean_forecast_ledger.py`` category (d) checks forecast prices
   only, so it cannot see these.

3. **Synthetic macro history.** Before #1149, ``HistoricalStore.get_macro()``
   could upsert ``MockDataEngine.fetch_macro_history()`` into
   ``macro_history`` under ``source='fred'``. That series comes from a fixed
   seed, so its 500 VIXCLS and T10Y2Y values are the same full-precision
   floats on every run; real FRED values have two or three decimals. A stored
   value equal (to 1e-9) to one of those generated values is reported as
   synthetic. The chance of a real value matching by accident is negligible.

4. **Leaked test rows in ``sizing_cap_events``.** The table had no test
   isolation until #1149. A real daemon cycle takes minutes, while a test run
   writes several "cycles" seconds apart. Rows whose ``cycle_id`` timestamp is
   within ``--burst-seconds`` (default 60) of a DIFFERENT cycle_id are
   reported as **likely test rows**; everything else is left as plausible.
   This is a timing heuristic, not proof.

Exit code: 0 when every check ran (a report, not a gate); 2 if the database
could not be read, including a non-SQLite ``DATABASE_URL`` (nothing was
checked, so it must not look like a clean audit). ``--json`` prints
machine-readable output.
"""
from __future__ import annotations

import argparse
import json
import logging
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

logger = logging.getLogger(__name__)

MOCK_CLOSE = 10.0
_FAR_LOW, _FAR_HIGH = 0.5, 2.0  # forecast/10 outside this band -> near-certain
_MACRO_MATCH_TOL = 1e-9
_START_RE = re.compile(r"OrchestratorDaemon started: engines warm, data_engine=([A-Za-z_][\w]*)")
# "*.log*" also catches RotatingFileHandler backups (investyo.log.1 .. .5),
# where the oldest start lines -- the pre-gate ones this audit looks for -- end up.
_LOG_GLOBS = ("*.log*", "*.out", "*.err")
_LINE_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})")
_BUSY_TIMEOUT_MS = 5000
_MAX_LOG_BYTES = 50 * 1024 * 1024  # read at most the last 50 MB of a log
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))


# --------------------------------------------------------------------------- #
# 1. Daemon start lines
# --------------------------------------------------------------------------- #
def _iter_log_files(dirs: Iterable[Path]) -> List[Path]:
    seen, out = set(), []
    for d in dirs:
        try:
            if not d or not d.is_dir():
                continue
            for pattern in _LOG_GLOBS:
                for p in d.rglob(pattern):
                    if p.is_file():
                        rp = p.resolve()
                        if rp not in seen:
                            seen.add(rp)
                            out.append(p)
        except OSError as exc:  # unreadable dir: report nothing for it
            logger.debug("skipping %s: %s", d, exc)
    return sorted(out)


def scan_daemon_starts(dirs: Iterable[Path]) -> Dict[str, Any]:
    starts: List[Dict[str, str]] = []
    files = _iter_log_files(dirs)
    for f in files:
        try:
            size = f.stat().st_size
            with f.open("rb") as fh:
                if size > _MAX_LOG_BYTES:
                    fh.seek(size - _MAX_LOG_BYTES)
                text = fh.read().decode("utf-8", errors="replace")
        except OSError:
            continue
        for line in text.splitlines():
            m = _START_RE.search(line)
            if m:
                ts = _LINE_TS_RE.match(line.strip())
                starts.append({"file": str(f), "engine": m.group(1),
                               "time": ts.group(1).replace("T", " ") if ts else "",
                               "line": line.strip()[:240]})
    # Chronological, so "last" and the [-10:] cut mean newest across every log
    # file. Lines with no parseable timestamp sort first (oldest).
    starts.sort(key=lambda s: s["time"])
    by_engine = Counter(s["engine"] for s in starts)
    return {
        "log_files_scanned": len(files),
        "start_lines": len(starts),
        "by_engine": dict(by_engine),
        "mock_starts": [s for s in starts if s["engine"] == "MockDataEngine"][-10:],
        "last_starts": starts[-5:],
    }


# --------------------------------------------------------------------------- #
# DB helpers
# --------------------------------------------------------------------------- #
def _tables(conn: sqlite3.Connection) -> set:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


# --------------------------------------------------------------------------- #
# 2. Forecast ledger actuals
# --------------------------------------------------------------------------- #
def scan_forecast_actuals(conn: sqlite3.Connection) -> Dict[str, Any]:
    if "forecast_errors" not in _tables(conn):
        return {"available": False, "reason": "no forecast_errors table"}
    rows = conn.execute(
        "SELECT id, symbol, model_name, horizon_days, forecast_ts, forecast_price, actual_price "
        "FROM forecast_errors WHERE actual_price IS NOT NULL AND ABS(actual_price - ?) < 1e-9",
        (MOCK_CLOSE,),
    ).fetchall()
    total_matured = conn.execute(
        "SELECT COUNT(*) FROM forecast_errors WHERE actual_price IS NOT NULL"
    ).fetchone()[0]
    near, ambiguous = [], []
    for rid, sym, model, hz, ts, fp, ap in rows:
        rec = {"id": rid, "symbol": sym, "model": model, "horizon_days": hz,
               "forecast_ts": ts, "forecast_price": fp, "actual_price": ap}
        ratio = (fp / MOCK_CLOSE) if fp is not None else None
        if ratio is not None and (ratio < _FAR_LOW or ratio > _FAR_HIGH):
            near.append(rec)
        else:
            ambiguous.append(rec)

    def _summ(recs: List[Dict[str, Any]]) -> Dict[str, Any]:
        ts = sorted(r["forecast_ts"] for r in recs if r["forecast_ts"])
        return {
            "rows": len(recs),
            "symbols": dict(Counter(r["symbol"] for r in recs).most_common(15)),
            "forecast_ts_range": [ts[0], ts[-1]] if ts else None,
            "example_ids": [r["id"] for r in recs[:10]],
        }

    return {"available": True, "matured_rows": total_matured,
            "near_certain": _summ(near), "ambiguous": _summ(ambiguous)}


# --------------------------------------------------------------------------- #
# 3. Synthetic macro history
# --------------------------------------------------------------------------- #
def mock_macro_values() -> Dict[str, List[float]]:
    """The exact values MockDataEngine.fetch_macro_history() generates."""
    from data_engine import MockDataEngine

    df = MockDataEngine().fetch_macro_history()
    return {col: sorted(float(v) for v in df[col].to_numpy()) for col in ("VIXCLS", "T10Y2Y")}


def _matches(value: float, sorted_vals: List[float]) -> bool:
    import bisect

    i = bisect.bisect_left(sorted_vals, value - _MACRO_MATCH_TOL)
    return i < len(sorted_vals) and abs(sorted_vals[i] - value) <= _MACRO_MATCH_TOL


def scan_macro_history(conn: sqlite3.Connection,
                       mock_values: Optional[Dict[str, List[float]]] = None) -> Dict[str, Any]:
    if "macro_history" not in _tables(conn):
        return {"available": False, "reason": "no macro_history table"}
    mock_values = mock_values if mock_values is not None else mock_macro_values()
    out: Dict[str, Any] = {"available": True, "series": {}}
    for series, vals in mock_values.items():
        rows = conn.execute(
            "SELECT date, value, source, fetched_at FROM macro_history "
            "WHERE series_id = ? AND value IS NOT NULL", (series,),
        ).fetchall()
        hits = [r for r in rows if _matches(float(r[1]), vals)]
        dates = sorted(r[0] for r in hits)
        fetched = sorted(r[3] for r in hits if r[3])
        out["series"][series] = {
            "stored_rows": len(rows),
            "synthetic_rows": len(hits),
            "synthetic_date_range": [dates[0], dates[-1]] if dates else None,
            "synthetic_fetched_at_range": [fetched[0], fetched[-1]] if fetched else None,
            "synthetic_sources": dict(Counter(r[2] for r in hits)),
        }
    return out


# --------------------------------------------------------------------------- #
# 4. Cap-audit test bursts
# --------------------------------------------------------------------------- #
def _parse_ts(s: Any) -> Optional[datetime]:
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(str(s).replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def scan_cap_audit(conn: sqlite3.Connection, burst_seconds: float = 60.0) -> Dict[str, Any]:
    if "sizing_cap_events" not in _tables(conn):
        return {"available": False, "reason": "no sizing_cap_events table"}
    rows = conn.execute("SELECT id, cycle_id, symbol FROM sizing_cap_events").fetchall()
    cycles: Dict[str, List[tuple]] = defaultdict(list)
    no_cycle = 0
    for rid, cid, sym in rows:
        if cid is None:
            no_cycle += 1
        else:
            cycles[cid].append((rid, sym))
    parsed = sorted((t, cid) for cid in cycles if (t := _parse_ts(cid)) is not None)
    burst_cycles = set()
    for i, (t, cid) in enumerate(parsed):
        for j in (i - 1, i + 1):
            if 0 <= j < len(parsed) and abs((parsed[j][0] - t).total_seconds()) <= burst_seconds:
                burst_cycles.add(cid)
                break
    test_rows = [(rid, sym, cid) for cid in burst_cycles for rid, sym in cycles[cid]]
    burst_times = sorted(_parse_ts(c) for c in burst_cycles)
    return {
        "available": True,
        "total_rows": len(rows),
        "rows_without_cycle_id": no_cycle,
        "cycles": len(cycles),
        "unparseable_cycle_ids": len(cycles) - len(parsed),
        "likely_test_rows": len(test_rows),
        "likely_test_cycles": len(burst_cycles),
        "likely_test_symbols": dict(Counter(s for _, s, _ in test_rows).most_common(10)),
        "likely_test_time_range": (
            [burst_times[0].isoformat(), burst_times[-1].isoformat()] if burst_times else None
        ),
        "plausible_real_rows": len(rows) - no_cycle - len(test_rows),
        "burst_seconds": burst_seconds,
    }


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #
def _sqlite_path(db_url: str) -> Optional[str]:
    from sqlalchemy.engine import make_url

    url = make_url(db_url)
    if url.get_backend_name() != "sqlite" or not url.database or url.database == ":memory:":
        return None
    return url.database


def run(db_path: Optional[str], log_dirs: List[Path], burst_seconds: float,
        mock_values: Optional[Dict[str, List[float]]] = None) -> Dict[str, Any]:
    report: Dict[str, Any] = {"generated_at": datetime.now(timezone.utc).isoformat(),
                              "database": db_path, "log_dirs": [str(d) for d in log_dirs]}
    report["daemon_starts"] = scan_daemon_starts(log_dirs)
    if db_path is None:
        report["db_error"] = "DATABASE_URL is not a SQLite file; this script reads SQLite only"
        return report
    if not Path(db_path).exists():
        report["db_error"] = f"database file not found: {db_path}"
        return report
    from db_config import sqlite_readonly_uri

    try:
        conn = sqlite3.connect(sqlite_readonly_uri(db_path), uri=True)
        conn.execute(f"PRAGMA busy_timeout={int(_BUSY_TIMEOUT_MS)}")
        # connect() opens lazily: read the schema now so an unopenable,
        # locked or corrupt file is reported here, not as a traceback.
        conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchall()
    except sqlite3.Error as exc:
        report["db_error"] = f"could not open database read-only: {exc}"
        return report
    try:
        report["forecast_actuals"] = scan_forecast_actuals(conn)
        report["macro_history"] = scan_macro_history(conn, mock_values)
        report["cap_audit"] = scan_cap_audit(conn, burst_seconds)
    except sqlite3.Error as exc:  # e.g. a lock held past busy_timeout mid-scan
        report["db_error"] = f"database read failed: {exc}"
    finally:
        conn.close()
    return report


def format_report(r: Dict[str, Any]) -> List[str]:
    L = [f"Synthetic-data leftovers audit (read-only) - {r['generated_at']}",
         f"Database: {r.get('database') or 'n/a'}", ""]
    d = r["daemon_starts"]
    L.append("1. Daemon start lines")
    L.append(f"   {d['start_lines']} start line(s) in {d['log_files_scanned']} log file(s); by engine: {d['by_engine'] or 'none found'}")
    if d["mock_starts"]:
        L.append("   !! The daemon started on MockDataEngine (every cycle of that run was synthetic):")
        L += [f"      {s['file']}: {s['line']}" for s in d["mock_starts"]]
    for s in d["last_starts"]:
        L.append(f"   last: {s['line']}  [{s['file']}]")
    if not d["start_lines"]:
        L.append("   No start line found. Check the log location (stack_daemon.log) by hand.")
    L.append("")
    if "db_error" in r:
        L.append(f"Database checks skipped: {r['db_error']}")
        return L
    f = r["forecast_actuals"]
    L.append("2. Forecast ledger: actual_price stamped with the synthetic $10.00")
    if not f["available"]:
        L.append(f"   unavailable: {f['reason']}")
    else:
        n, a = f["near_certain"], f["ambiguous"]
        L.append(f"   {f['matured_rows']} matured rows checked")
        L.append(f"   near-certain (forecast far from $10): {n['rows']} rows; symbols {n['symbols'] or '-'}; forecast_ts {n['forecast_ts_range'] or '-'}")
        L.append(f"   ambiguous (forecast itself near $10): {a['rows']} rows; symbols {a['symbols'] or '-'}")
        if n["rows"]:
            L.append(f"   example ids: {n['example_ids']}")
    L.append("")
    m = r["macro_history"]
    L.append("3. macro_history: values equal to MockDataEngine's fixed-seed series")
    if not m["available"]:
        L.append(f"   unavailable: {m['reason']}")
    else:
        for s, v in m["series"].items():
            L.append(f"   {s}: {v['synthetic_rows']} synthetic of {v['stored_rows']} rows; dates {v['synthetic_date_range'] or '-'}; fetched {v['synthetic_fetched_at_range'] or '-'}; sources {v['synthetic_sources'] or '-'}")
    L.append("")
    c = r["cap_audit"]
    L.append("4. sizing_cap_events: likely leaked test rows (cycles within "
             f"{c.get('burst_seconds', '?')}s of another cycle)")
    if not c["available"]:
        L.append(f"   unavailable: {c['reason']}")
    else:
        L.append(f"   {c['total_rows']} rows in {c['cycles']} cycles ({c['rows_without_cycle_id']} without cycle_id, {c['unparseable_cycle_ids']} unparseable cycle ids)")
        L.append(f"   likely test: {c['likely_test_rows']} rows in {c['likely_test_cycles']} cycles; symbols {c['likely_test_symbols'] or '-'}; time {c['likely_test_time_range'] or '-'}")
        L.append(f"   plausible real: {c['plausible_real_rows']} rows")
    L.append("")
    L.append("Nothing was changed. Findings are reports only; cleanup is a separate, explicit step.")
    return L


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--json", action="store_true", help="print machine-readable JSON")
    p.add_argument("--db", help="SQLite file to read (default: the configured DATABASE_URL)")
    p.add_argument("--log-dir", action="append", default=[],
                   help="extra directory to scan for daemon logs (repeatable)")
    p.add_argument("--burst-seconds", type=float, default=60.0)
    args = p.parse_args(argv)

    from settings import settings

    if args.db:
        db_path: Optional[str] = args.db
    else:
        from db_config import resolve_database_url

        db_path = _sqlite_path(resolve_database_url())
    dirs = [Path(d) for d in args.log_dir]
    for d in (getattr(settings, "OUTPUT_DIR", None), _REPO_ROOT / "output",
              Path(settings.LOCAL_DATA_ROOT) / "logs"):
        if d is not None:
            dirs.append(Path(d))
    report = run(db_path, dirs, args.burst_seconds)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print("\n".join(format_report(report)))
    return 2 if "db_error" in report else 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
