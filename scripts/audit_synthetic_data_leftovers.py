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
   data_engine=...`` line in the log files under ``OUTPUT_DIR``, this checkout's
   ``output/``, the MAIN checkout's ``output/`` (where the stack service writes
   ``stack_daemon.log``, even when this script runs from a git worktree) and
   ``LOCAL_DATA_ROOT/logs``. Files are streamed in full, so the oldest start
   lines in a multi-hundred-MB log are read too. ``data_engine=MockDataEngine``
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
   isolation until #1149. The daemon always writes an ISO-timestamp
   ``cycle_id`` and one row per universe symbol (26+ per cycle on the live
   DB). A row is reported as a **likely test row** when its cycle_id is not a
   timestamp at all (e.g. ``"cycle-1"``), when its cycle has fewer than
   ``--min-cycle-rows`` (default 10) rows (a test run's single-ticker cycle,
   e.g. ``tests/test_orchestrator_e2e.py``), or when its cycle is within
   ``--burst-seconds`` (default 60) of a DIFFERENT cycle (a real daemon cycle
   takes minutes). Everything else is left as plausible. These are
   heuristics, not proof.

5. **risk_gate_blocks.jsonl fixture lines** (``OUTPUT_DIR`` / checkout ``output/``
   / ``--log-dir``, streamed). Rules, each with a confidence: ``test_strategy_id``
   (``test``, ``test_strategy``, ``mcp-agent`` and test-prefixed ids; high),
   ``ts_outside_lifetime`` (before ``--lifetime-start``, default 2026-06-01, or in
   the future; high), ``fixture_reason`` (the ``of $1,000 equity)`` unit-test
   text; medium), ``ts_unparseable`` (low). A line matching several rules counts
   once in ``suspect_lines``; per-rule counts and overlaps are reported, plus the
   latest suspect ts. On-the-hour timestamps are an informational count only
   (real hourly cycles produce them).

6. **State-snapshot history** (``history/state_snapshot_*.json``). Runs of
   ``--frozen-min-run`` (default 5) consecutive snapshot dates with an identical
   ``vix`` / ``yield_curve`` / ``sahm_rule`` / ``high_yield_oas`` (series
   VIXCLS / T10Y2Y / SAHMREALTIME / BAMLH0A0HYM2, the mapping in
   ``main_orchestrator._write_state_snapshot``) are flagged only when
   ``macro_history`` for that series moved over the same dates; a run where FRED
   was also flat, or with under two FRED points, is listed as not flagged. Also
   counts ``market_regime == 'UNKNOWN'``.

7. **``source='test'`` rows** in every table with a ``source`` column, and (info
   only) exact 00:00:00 / 12:00:00 timestamps.

8. **forecast_errors duplicate density**: rows per (symbol, model_name,
   horizon_days, ET date of forecast_ts); months whose median exceeds 2 are
   flagged.

Each of 5-8 reports the earliest clean date. A section that fails prints its
own error and the rest still run. ``--out PATH`` additionally writes the same
JSON manifest to PATH (the only thing the script ever writes).

Exit code: 0 when every check ran (a report, not a gate); 2 if the database
could not be read, including a non-SQLite ``DATABASE_URL`` (nothing was
checked, so it must not look like a clean audit). ``--json`` prints
machine-readable output.
"""
from __future__ import annotations

import argparse
import bisect
import json
import logging
import re
import sqlite3
import sys
from collections import Counter, defaultdict
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

MOCK_CLOSE = 10.0
_FAR_LOW, _FAR_HIGH = 0.5, 2.0  # forecast/10 outside this band -> near-certain
_MACRO_MATCH_TOL = 1e-9
_START_RE = re.compile(r"OrchestratorDaemon started: engines warm, data_engine=([A-Za-z_][\w]*)")
# "*.log*" also catches RotatingFileHandler backups (investyo.log.1 .. .5),
# where the oldest start lines -- the pre-gate ones this audit looks for -- end up.
_LOG_GLOBS = ("*.log*", "*.out", "*.err")
_START_MARKER = b"OrchestratorDaemon started"  # cheap bytes prefilter before decode + regex
_LINE_TS_RE = re.compile(r"^(\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}:\d{2})")
_BUSY_TIMEOUT_MS = 5000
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


def _main_checkout_root(repo_root: Path) -> Optional[Path]:
    """The main checkout when ``repo_root`` is a git worktree (its ``.git`` is a
    ``gitdir: <main>/.git/worktrees/<name>`` file), else None."""
    git = repo_root / ".git"
    try:
        if not git.is_file():
            return None
        first = git.read_text(encoding="utf-8").strip().splitlines()[0]
    except (OSError, IndexError):
        return None
    if not first.startswith("gitdir:"):
        return None
    gitdir = Path(first[len("gitdir:"):].strip())
    if not gitdir.is_absolute():
        gitdir = (repo_root / gitdir).resolve()
    # <main>/.git/worktrees/<name> -> <main>
    return gitdir.parent.parent.parent if gitdir.parent.name == "worktrees" else None


def scan_daemon_starts(dirs: Iterable[Path]) -> Dict[str, Any]:
    starts: List[Dict[str, str]] = []
    files = _iter_log_files(dirs)
    for f in files:
        try:
            # Streamed line by line (no size cap): the pre-gate start lines this
            # audit looks for sit at the START of a long-lived append-only log.
            with f.open("rb") as fh:
                for raw in fh:
                    if _START_MARKER not in raw:
                        continue
                    line = raw.decode("utf-8", errors="replace").strip()
                    m = _START_RE.search(line)
                    if m:
                        ts = _LINE_TS_RE.match(line)
                        starts.append({"file": str(f), "engine": m.group(1),
                                       "time": ts.group(1).replace("T", " ") if ts else "",
                                       "line": line[:240]})
        except OSError:
            continue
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


def scan_cap_audit(conn: sqlite3.Connection, burst_seconds: float = 60.0,
                   min_cycle_rows: int = 10) -> Dict[str, Any]:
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
    parsed_ids = {cid for _, cid in parsed}
    # The daemon only ever writes isoformat cycle ids, so any other id is a test row.
    unparseable = {cid for cid in cycles if cid not in parsed_ids}
    burst_cycles = set()
    for i, (t, cid) in enumerate(parsed):
        for j in (i - 1, i + 1):
            if 0 <= j < len(parsed) and abs((parsed[j][0] - t).total_seconds()) <= burst_seconds:
                burst_cycles.add(cid)
                break
    # A daemon cycle writes one row per universe symbol; a lone test run's cycle
    # (one module-scoped pipeline run per pytest session) writes one or a few.
    small_cycles = {cid for cid in parsed_ids if len(cycles[cid]) < min_cycle_rows}
    test_cycles = burst_cycles | small_cycles | unparseable
    test_rows = [(rid, sym, cid) for cid in test_cycles for rid, sym in cycles[cid]]
    burst_times = sorted(t for c in (burst_cycles | small_cycles) if (t := _parse_ts(c)) is not None)
    return {
        "available": True,
        "total_rows": len(rows),
        "rows_without_cycle_id": no_cycle,
        "cycles": len(cycles),
        "unparseable_cycle_ids": len(unparseable),
        "likely_test_rows": len(test_rows),
        "likely_test_cycles": len(test_cycles),
        "likely_test_cycles_by_reason": {
            "non_timestamp_cycle_id": len(unparseable),
            "small_cycle": len(small_cycles),
            "burst": len(burst_cycles),
        },
        "likely_test_symbols": dict(Counter(s for _, s, _ in test_rows).most_common(10)),
        "likely_test_time_range": (
            [burst_times[0].isoformat(), burst_times[-1].isoformat()] if burst_times else None
        ),
        "plausible_real_rows": len(rows) - no_cycle - len(test_rows),
        "burst_seconds": burst_seconds,
        "min_cycle_rows": min_cycle_rows,
    }


# --------------------------------------------------------------------------- #
# Shared helpers for the live-record sections (5-8)
# --------------------------------------------------------------------------- #
PLATFORM_START = "2026-06-01"  # the platform has no real data before this date
_ET = ZoneInfo("America/New_York")
_VALUE_TOL = 1e-9
# Test / fixture strategy ids: exact names, or a test-ish prefix followed by
# nothing or a separator. Real ids look like "main_pipeline" or "<pilot>/<variant>".
_TEST_STRATEGY_EXACT = frozenset({"test", "test_strategy", "mcp-agent", "mcp_agent",
                                  "pytest", "dummy", "fixture", "unit_test"})
_TEST_STRATEGY_RE = re.compile(r"^(test|pytest|mock|dummy|fixture)([_\- :/].*)?$", re.IGNORECASE)
# The unit-test equity fixture's reason text: "... max $1,000 (100% of $1,000 equity)".
_FIXTURE_REASON_RE = re.compile(r"of \$1,000 equity\)")
_SNAPSHOT_FILE_RE = re.compile(r"^state_snapshot_(\d{4})(\d{2})(\d{2})T\d{6}Z\.json$")
# snapshot key -> macro_history series_id (main_orchestrator._write_state_snapshot)
SNAPSHOT_MACRO_SERIES = {"vix": "VIXCLS", "yield_curve": "T10Y2Y",
                         "sahm_rule": "SAHMREALTIME", "high_yield_oas": "BAMLH0A0HYM2"}
_TS_COLUMNS = ("timestamp", "ts", "decision_ts", "created_at", "recorded_at",
               "forecast_ts", "entered_at", "decided_at")
_DATE_COLUMNS = ("date",) + _TS_COLUMNS + ("fetched_at",)
_TEST_SOURCES = ("test",)


def _day_after(day: Optional[str]) -> Optional[str]:
    if not day:
        return None
    try:
        return (date.fromisoformat(str(day)[:10]) + timedelta(days=1)).isoformat()
    except ValueError:
        return None


def _next_month(month: str) -> str:
    y, m = int(month[:4]), int(month[5:7])
    return f"{y + (m == 12)}-{1 if m == 12 else m + 1:02d}"


def _safe_section(fn, *args, **kwargs) -> Dict[str, Any]:
    """Fail soft: a broken section reports its error, the rest still run."""
    try:
        return fn(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001 -- CONSTRAINT #6, one section never kills the audit
        logger.debug("section %s failed", getattr(fn, "__name__", fn), exc_info=True)
        return {"available": False, "error": f"{type(exc).__name__}: {exc}"}


def _qi(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


def _find_files(dirs: Iterable[Path], rel: str) -> List[Path]:
    seen, out = set(), []
    for d in dirs:
        try:
            p = Path(d) / rel
            if p.is_file() and p.resolve() not in seen:
                seen.add(p.resolve())
                out.append(p)
        except OSError:
            continue
    return out


def _find_snapshots(dirs: Iterable[Path]) -> List[Path]:
    seen, out = set(), []
    for d in dirs:
        try:
            h = Path(d) / "history"
            if not h.is_dir():
                continue
            for p in sorted(h.glob("state_snapshot_*.json")):
                if p.resolve() not in seen:
                    seen.add(p.resolve())
                    out.append(p)
        except OSError:
            continue
    # One timeline across directories; a date in two checkouts reads as two snapshots of that day.
    return sorted(out, key=lambda p: p.name)


# --------------------------------------------------------------------------- #
# 5. risk_gate_blocks.jsonl fixture lines
# --------------------------------------------------------------------------- #
def _is_on_the_hour(dt: datetime) -> bool:
    return dt.minute == 0 and dt.second == 0 and dt.microsecond == 0


def scan_risk_gate_log(files: List[Path], lifetime_start: str = PLATFORM_START,
                       now: Optional[datetime] = None) -> Dict[str, Any]:
    """Count test/fixture lines in ``risk_gate_blocks.jsonl`` (streamed).

    Rules (a line matching several counts once in ``suspect_lines``):
    ``test_strategy_id`` (high), ``ts_outside_lifetime`` (high: before the
    platform existed or in the future), ``fixture_reason`` (medium: the
    ``of $1,000 equity)`` text the unit-test equity fixture produces),
    ``ts_unparseable`` (low). On-the-hour timestamps are informational only.
    """
    if not files:
        return {"available": False, "reason": "no risk_gate_blocks.jsonl found"}
    now = now or datetime.now(timezone.utc)
    start_dt = datetime.fromisoformat(lifetime_start).replace(tzinfo=timezone.utc)
    future_cut = now + timedelta(days=1)
    rules = ("test_strategy_id", "ts_outside_lifetime", "fixture_reason", "ts_unparseable")
    per_rule: Counter = Counter()
    combos: Counter = Counter()
    suspect_ids: Counter = Counter()
    total = bad_json = suspect = on_hour = 0
    latest_suspect_ts: Optional[datetime] = None
    latest_suspect_line = None  # (file, line_no, ts_str) of the last suspect line in file order
    latest_inlife_suspect: Optional[datetime] = None
    clean_min: Optional[datetime] = None
    clean_max: Optional[datetime] = None
    for f in files:
        try:
            with f.open("rb") as fh:
                for line_no, raw in enumerate(fh, 1):
                    raw = raw.strip()
                    if not raw:
                        continue
                    try:
                        row = json.loads(raw)
                        if not isinstance(row, dict):
                            raise ValueError("not an object")
                    except ValueError:
                        bad_json += 1
                        continue
                    total += 1
                    ts = _parse_ts(row.get("ts"))
                    hit = []
                    sid = str(row.get("strategy_id") or "")
                    if sid.lower() in _TEST_STRATEGY_EXACT or _TEST_STRATEGY_RE.match(sid):
                        hit.append("test_strategy_id")
                    if ts is None:
                        hit.append("ts_unparseable")
                    elif ts < start_dt or ts > future_cut:
                        hit.append("ts_outside_lifetime")
                    if _FIXTURE_REASON_RE.search(str(row.get("reason") or "")):
                        hit.append("fixture_reason")
                    if ts is not None and _is_on_the_hour(ts):
                        on_hour += 1
                    if not hit:
                        if ts is not None:
                            clean_min = ts if clean_min is None or ts < clean_min else clean_min
                            clean_max = ts if clean_max is None or ts > clean_max else clean_max
                        continue
                    suspect += 1
                    for h in hit:
                        per_rule[h] += 1
                    if len(hit) > 1:
                        combos["+".join(hit)] += 1
                    suspect_ids[sid or "(none)"] += 1
                    latest_suspect_line = (str(f), line_no, row.get("ts"))
                    if ts is not None:
                        if latest_suspect_ts is None or ts > latest_suspect_ts:
                            latest_suspect_ts = ts
                        if start_dt <= ts <= future_cut and (
                                latest_inlife_suspect is None or ts > latest_inlife_suspect):
                            latest_inlife_suspect = ts
        except OSError as exc:
            return {"available": False, "reason": f"could not read {f}: {exc}"}
    # The earliest clean date can only come from in-lifetime timestamps: a
    # fixture line stamped 2024 says nothing about when it was written.
    earliest_clean = _day_after(latest_inlife_suspect.date().isoformat()
                                if latest_inlife_suspect else None)
    return {
        "available": True,
        "files": [str(f) for f in files],
        "lines": total,
        "unparseable_json_lines": bad_json,
        "suspect_lines": suspect,
        "clean_lines": total - suspect,
        "per_rule": {r: per_rule.get(r, 0) for r in rules},
        "rule_confidence": {"test_strategy_id": "high", "ts_outside_lifetime": "high",
                            "fixture_reason": "medium", "ts_unparseable": "low"},
        "overlaps": dict(combos),
        "suspect_by_strategy_id": dict(suspect_ids.most_common(10)),
        "latest_suspect_ts": latest_suspect_ts.isoformat() if latest_suspect_ts else None,
        "latest_suspect_line": (
            {"file": latest_suspect_line[0], "line": latest_suspect_line[1],
             "ts": latest_suspect_line[2]} if latest_suspect_line else None),
        "latest_in_lifetime_suspect_ts": (
            latest_inlife_suspect.isoformat() if latest_inlife_suspect else None),
        "earliest_clean_date": earliest_clean,
        "clean_ts_range": ([clean_min.isoformat(), clean_max.isoformat()]
                           if clean_min and clean_max else None),
        "on_the_hour_lines_informational": on_hour,
        "lifetime_start": lifetime_start,
    }


# --------------------------------------------------------------------------- #
# 6. State-snapshot history: frozen macro values
# --------------------------------------------------------------------------- #
def _finite(v: Any) -> Optional[float]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = float(v)
    return v if v == v and v not in (float("inf"), float("-inf")) else None


def _collect_snapshot_days(history_files: List[Path]) -> Dict[str, Any]:
    """One pass over the snapshot files (one JSON document in memory at a time)."""
    days: Dict[str, Dict[str, List[float]]] = defaultdict(lambda: defaultdict(list))
    unknown: Counter = Counter()  # date -> snapshots whose market_regime is UNKNOWN
    snaps = unreadable = unknown_total = 0
    for f in history_files:
        m = _SNAPSHOT_FILE_RE.match(f.name)
        if not m:
            continue
        day = f"{m.group(1)}-{m.group(2)}-{m.group(3)}"
        try:
            with f.open("rb") as fh:
                data = json.load(fh)
        except (OSError, ValueError):
            unreadable += 1
            continue
        if not isinstance(data, dict):
            unreadable += 1
            continue
        snaps += 1
        for key in SNAPSHOT_MACRO_SERIES:
            v = _finite(data.get(key))
            if v is not None:
                days[key][day].append(v)
        regime = data.get("market_regime")
        if isinstance(regime, str) and regime.strip().upper() == "UNKNOWN":
            unknown[day] += 1
            unknown_total += 1
        del data
    return {"days": days, "unknown": unknown, "snapshots": snaps,
            "unreadable": unreadable, "unknown_total": unknown_total}


# series_id -> (frequency, publication lag in days). A value dated D is only *known* from
# D + lag: daily FRED series publish the next business day; SAHMREALTIME is a monthly
# series dated the 1st and released about the first Friday of the next month.
SERIES_RELEASE = {"VIXCLS": ("daily", 1), "T10Y2Y": ("daily", 1),
                  "BAMLH0A0HYM2": ("daily", 1), "SAHMREALTIME": ("monthly", 35)}
_MONTHLY_MIN_SPAN_DAYS = 31  # a monthly series needs a run to span >= one release cycle


def _as_known_values(fred: List[Any], days: List[str], lag_days: int) -> List[float]:
    """FRED value as known on each snapshot date: the latest observation dated
    <= (date - lag). Dates with nothing yet published are skipped (never filled)."""
    obs_dates = [d for d, _ in fred]
    out: List[float] = []
    for day in days:
        try:
            cutoff = (date.fromisoformat(day) - timedelta(days=lag_days)).isoformat()
        except ValueError:
            continue
        i = bisect.bisect_right(obs_dates, cutoff)
        if i:
            out.append(fred[i - 1][1])
    return out


def _frozen_runs(per_day: Dict[str, List[float]], min_run: int) -> List[Dict[str, Any]]:
    """Runs of >= ``min_run`` consecutive snapshot dates with one identical value.
    A date whose own snapshots disagree breaks the run."""
    runs: List[Dict[str, Any]] = []
    cur: List[str] = []
    cur_val: Optional[float] = None

    def _flush() -> None:
        if len(cur) >= min_run and cur_val is not None:
            runs.append({"first": cur[0], "last": cur[-1], "days": len(cur), "value": cur_val})

    for day in sorted(per_day):
        vals = per_day[day]
        v = vals[0] if max(vals) - min(vals) <= _VALUE_TOL else None
        if v is not None and cur and cur_val is not None and abs(v - cur_val) <= _VALUE_TOL:
            cur.append(day)
            continue
        _flush()
        cur, cur_val = ([day], v) if v is not None else ([], None)
    _flush()
    return runs


def scan_snapshot_history(history_files: List[Path], conn: Optional[sqlite3.Connection],
                          min_run: int = 5) -> Dict[str, Any]:
    if not history_files:
        return {"available": False, "reason": "no OUTPUT_DIR/history/state_snapshot_*.json found"}
    col = _collect_snapshot_days(history_files)
    have_macro = conn is not None and "macro_history" in _tables(conn)
    out: Dict[str, Any] = {
        "available": True, "snapshot_files": len(history_files),
        "snapshots_read": col["snapshots"], "unreadable_snapshots": col["unreadable"],
        "min_run_days": min_run, "fred_comparison": "macro_history" if have_macro else "unavailable",
        "series": {},
    }
    flagged_last: List[str] = []
    all_dates = sorted({d for per in col["days"].values() for d in per})
    for key, series_id in SNAPSHOT_MACRO_SERIES.items():
        per_day = col["days"].get(key, {})
        runs = _frozen_runs(per_day, min_run)
        freq, lag = SERIES_RELEASE.get(series_id, ("daily", 1))
        fred: List[Any] = []
        if have_macro and runs:
            fred = [(str(r[0])[:10], float(r[1])) for r in conn.execute(
                "SELECT date, value FROM macro_history WHERE series_id = ? AND value IS NOT NULL "
                "ORDER BY substr(date,1,10), fetched_at", (series_id,))]
        frozen, fred_flat, unverifiable, short = [], [], [], []
        for run in runs:
            rec = dict(run)
            rec["frequency"], rec["publication_lag_days"] = freq, lag
            span = (date.fromisoformat(run["last"]) - date.fromisoformat(run["first"])).days
            if freq == "monthly" and span < _MONTHLY_MIN_SPAN_DAYS:
                rec["span_days"] = span
                short.append(rec)  # flat inside one release cycle: expected, not a defect
                continue
            run_days = [d for d in per_day if run["first"] <= d <= run["last"]]
            rows = _as_known_values(fred, run_days, lag) if have_macro else []
            if len(rows) < 2:
                rec["fred_points"] = len(rows)
                unverifiable.append(rec)
                continue
            rec.update(fred_points=len(rows), fred_min=min(rows), fred_max=max(rows),
                       fred_basis="as known on each snapshot date (publication lag applied)")
            (frozen if max(rows) - min(rows) > _VALUE_TOL else fred_flat).append(rec)
        if frozen:
            flagged_last.append(max(r["last"] for r in frozen))
        out["series"][series_id] = {
            "snapshot_key": key,
            "frequency": freq, "publication_lag_days": lag,
            "dates_with_value": len(per_day),
            "frozen_runs": frozen,
            "runs_where_fred_also_flat": fred_flat,
            "runs_fred_unverifiable": unverifiable,
            "runs_shorter_than_release_cycle": short,
            "confidence": "high (snapshot flat while the FRED value known on those dates changed)",
        }
    unk_dates = sorted(col["unknown"])
    out["market_regime_unknown"] = {
        "snapshots": col["unknown_total"],
        "dates": len(unk_dates),
        "date_range": [unk_dates[0], unk_dates[-1]] if unk_dates else None,
        "confidence": "medium (the explicit fallback label: no live DTO regime reached the writer)",
    }
    if unk_dates:
        flagged_last.append(unk_dates[-1])
    last_flag = max(flagged_last) if flagged_last else None
    # A run needs min_run snapshot dates, so the last min_run-1 dates cannot be judged yet:
    # "no flag after" is the absence of a flag, not proof those dates are clean.
    tail = all_dates[-(min_run - 1):] if min_run > 1 else []
    out["no_flag_after_date"] = _day_after(last_flag)
    out["earliest_clean_date"] = out["no_flag_after_date"]  # legacy key, same value
    out["latest_snapshot_date"] = all_dates[-1] if all_dates else None
    out["unjudgeable_tail_dates"] = len(tail)
    out["unjudgeable_from"] = tail[0] if tail else None
    out["clean_date_note"] = (
        f"no flag from this date on; the last {len(tail)} snapshot date(s)"
        f"{' (from ' + tail[0] + ')' if tail else ''} are too recent to judge (a run needs {min_run})")
    return out


# --------------------------------------------------------------------------- #
# 7. source='test' rows and fixture timestamps
# --------------------------------------------------------------------------- #
def scan_test_source_rows(conn: sqlite3.Connection) -> Dict[str, Any]:
    tables = sorted(_tables(conn))
    by_table: Dict[str, Any] = {}
    midnight_noon: Dict[str, Any] = {}
    latest_dates: List[str] = []
    for t in tables:
        try:
            cols = {r[1]: (r[2] or "").upper() for r in conn.execute(f"PRAGMA table_info({_qi(t)})")}
        except sqlite3.Error:
            continue
        lower = {c.lower(): c for c in cols}
        if "source" in lower:
            src = _qi(lower["source"])
            marks = ",".join("?" for _ in _TEST_SOURCES)
            count_sql = f"SELECT COUNT(*) FROM {_qi(t)} WHERE lower({src}) IN ({marks})"  # nosec B608 -- identifiers from sqlite_master/PRAGMA, _qi-quoted; values bound
            n = conn.execute(count_sql, _TEST_SOURCES).fetchone()[0]
            dcol = next((lower[c] for c in _DATE_COLUMNS if c in lower), None)
            rng = None
            if n and dcol:
                lo, hi = conn.execute(
                    f"SELECT MIN({_qi(dcol)}), MAX({_qi(dcol)}) FROM {_qi(t)} "
                    f"WHERE lower({src}) IN ({marks})", _TEST_SOURCES).fetchone()  # nosec B608 -- identifiers from sqlite_master/PRAGMA, _qi-quoted; values bound
                rng = [lo, hi]
                if hi:
                    latest_dates.append(str(hi)[:10])
            sources = conn.execute(
                f"SELECT {src}, COUNT(*) FROM {_qi(t)} GROUP BY {src} ORDER BY 2 DESC LIMIT 10").fetchall()  # nosec B608 -- identifiers from sqlite_master/PRAGMA, _qi-quoted; values bound
            by_table[t] = {"source_column": lower["source"], "rows_source_test": n,
                           "date_column": dcol, "test_date_range": rng,
                           "sources_top": {str(k): v for k, v in sources}}
        tcol = next((lower[c] for c in _TS_COLUMNS if c in lower), None)
        if tcol and not cols[tcol].startswith(("INT", "REAL", "FLOAT", "NUM")):
            c = _qi(tcol)
            hit, tot = conn.execute(
                f"SELECT SUM(CASE WHEN length({c}) >= 19 AND substr({c},12,8) IN "
                f"('00:00:00','12:00:00') THEN 1 ELSE 0 END), COUNT(*) FROM {_qi(t)}").fetchone()  # nosec B608 -- identifiers from sqlite_master/PRAGMA, _qi-quoted; values bound
            if hit:
                midnight_noon[t] = {"column": tcol, "rows": int(hit), "of": int(tot)}
    total_test = sum(v["rows_source_test"] for v in by_table.values())
    return {
        "available": True,
        "rule": "lower(source) = 'test' in every table with a source column (confidence high)",
        "tables_with_source_column": sorted(by_table),
        "rows_source_test": total_test,
        "by_table": by_table,
        "earliest_clean_date": _day_after(max(latest_dates)) if latest_dates else None,
        "midnight_or_noon_timestamps_informational": midnight_noon,
    }


# --------------------------------------------------------------------------- #
# 8. forecast_errors duplicate density
# --------------------------------------------------------------------------- #
def _et_date(ts: Any) -> Optional[str]:
    dt = _parse_ts(ts)
    return dt.astimezone(_ET).date().isoformat() if dt else None


def _hist_median(hist: Counter) -> float:
    """Median of a value->count histogram (mean of the two middle values when even)."""
    n = sum(hist.values())
    vals = sorted(hist)

    def _kth(k: int) -> int:  # 1-based
        acc = 0
        for v in vals:
            acc += hist[v]
            if acc >= k:
                return v
        return vals[-1]

    return (_kth(n // 2) + _kth(n // 2 + 1)) / 2.0 if n % 2 == 0 else float(_kth(n // 2 + 1))


def _hist_quantile(hist: Counter, q: float) -> float:
    """Nearest-rank quantile of a value->count histogram."""
    n = sum(hist.values())
    if n == 0:
        return float("nan")
    rank = max(1, int(-(-q * n // 1)))  # ceil(q*n)
    acc = 0
    for v in sorted(hist):
        acc += hist[v]
        if acc >= rank:
            return float(v)
    return float(max(hist))


def scan_forecast_duplicates(conn: sqlite3.Connection, threshold: float = 2.0) -> Dict[str, Any]:
    if "forecast_errors" not in _tables(conn):
        return {"available": False, "reason": "no forecast_errors table"}
    keys: Dict[tuple, int] = {}
    skipped = rows_n = 0
    cur = conn.execute("SELECT symbol, model_name, horizon_days, forecast_ts FROM forecast_errors")
    while True:
        batch = cur.fetchmany(20000)  # bounded memory: one counter slot per distinct key
        if not batch:
            break
        for sym, model, hz, ts in batch:
            day = _et_date(ts)
            if day is None:
                skipped += 1
                continue
            rows_n += 1
            k = (sym, model, hz, day)
            keys[k] = keys.get(k, 0) + 1
    by_month_hist: Dict[str, Counter] = defaultdict(Counter)
    by_month_rows: Counter = Counter()
    for (_s, _m, _h, day), n in keys.items():
        by_month_hist[day[:7]][n] += 1
        by_month_rows[day[:7]] += n
    months, flagged = {}, []
    for mon in sorted(by_month_hist):
        h = by_month_hist[mon]
        med = _hist_median(h)
        keys_n = sum(h.values())
        months[mon] = {"rows": by_month_rows[mon], "keys": keys_n, "median_rows_per_key": med,
                       "p95_rows_per_key": _hist_quantile(h, 0.95),
                       "max_rows_per_key": max(h), "excess_rows": by_month_rows[mon] - keys_n,
                       "flagged": med > threshold}
        if med > threshold:
            flagged.append(mon)
    all_hist: Counter = Counter()
    for h in by_month_hist.values():
        all_hist.update(h)
    return {
        "available": True,
        "overall_p95_rows_per_key": _hist_quantile(all_hist, 0.95) if all_hist else None,
        "overall_max_rows_per_key": max(all_hist) if all_hist else None,
        "rule": (f"rows per (symbol, model_name, horizon_days, ET date of forecast_ts); "
                 f"month flagged when median > {threshold:g}"),
        "confidence": "high (a daily forecaster writes about 1 row per key; density is a duplicate-write defect)",
        "rows": rows_n, "rows_skipped_bad_ts": skipped, "threshold": threshold,
        "months": months, "flagged_months": flagged,
        "no_flag_after_month": _next_month(max(flagged)) if flagged else None,
        "earliest_clean_month": _next_month(max(flagged)) if flagged else None,  # legacy key
        "clean_month_note": ("no month flagged from this one on (median rule); a minority of keys "
                             "can still be duplicated, see p95/max rows per key"),
    }


# --------------------------------------------------------------------------- #
# Driver
# --------------------------------------------------------------------------- #
def run(db_path: Optional[str], log_dirs: List[Path], burst_seconds: float,
        mock_values: Optional[Dict[str, List[float]]] = None,
        min_cycle_rows: int = 10, frozen_min_run: int = 5,
        lifetime_start: str = PLATFORM_START) -> Dict[str, Any]:
    report: Dict[str, Any] = {"generated_at": datetime.now(timezone.utc).isoformat(),
                              "database": db_path, "log_dirs": [str(d) for d in log_dirs]}
    report["daemon_starts"] = scan_daemon_starts(log_dirs)
    # Sections 5-6 read files (risk_gate_blocks.jsonl, history/state_snapshot_*.json)
    # under the same directories; section 6 adds the FRED comparison once the DB is open.
    report["risk_gate_blocks"] = _safe_section(
        scan_risk_gate_log, _find_files(log_dirs, "risk_gate_blocks.jsonl"), lifetime_start)
    snapshot_files = _find_snapshots(log_dirs)
    if db_path is None:
        report["db_error"] = "DATABASE_URL is not a SQLite file; this script reads SQLite only"
        report["snapshot_history"] = _safe_section(scan_snapshot_history, snapshot_files, None, frozen_min_run)
        return report
    if not Path(db_path).exists():
        report["db_error"] = f"database file not found: {db_path}"
        report["snapshot_history"] = _safe_section(scan_snapshot_history, snapshot_files, None, frozen_min_run)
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
        report["snapshot_history"] = _safe_section(scan_snapshot_history, snapshot_files, None, frozen_min_run)
        return report
    try:
        report["forecast_actuals"] = scan_forecast_actuals(conn)
        report["macro_history"] = scan_macro_history(conn, mock_values)
        report["cap_audit"] = scan_cap_audit(conn, burst_seconds, min_cycle_rows)
        report["snapshot_history"] = _safe_section(scan_snapshot_history, snapshot_files, conn, frozen_min_run)
        report["test_source_rows"] = _safe_section(scan_test_source_rows, conn)
        report["forecast_duplicates"] = _safe_section(scan_forecast_duplicates, conn)
    except sqlite3.Error as exc:  # e.g. a lock held past busy_timeout mid-scan
        report["db_error"] = f"database read failed: {exc}"
    finally:
        conn.close()
    return report


def _unavailable(sec: Optional[Dict[str, Any]]) -> Optional[str]:
    if sec is None:
        return "not run"
    if not sec.get("available", True):
        return "unavailable: " + str(sec.get("error") or sec.get("reason") or "unknown")
    return None


def _fmt_live_record_file_sections(r: Dict[str, Any]) -> List[str]:
    L: List[str] = []
    g = r.get("risk_gate_blocks")
    L.append("5. risk_gate_blocks.jsonl: test/fixture lines (a line matching several rules counts once)")
    if (u := _unavailable(g)):
        L.append(f"   {u}")
    else:
        L.append(f"   {g['lines']} lines; suspect {g['suspect_lines']} (clean {g['clean_lines']}); "
                 f"per rule {g['per_rule']} [confidence {g['rule_confidence']}]")
        L.append(f"   overlaps {g['overlaps'] or '-'}; suspect by strategy_id {g['suspect_by_strategy_id'] or '-'}")
        L.append(f"   latest suspect ts {g['latest_suspect_ts'] or '-'}; latest in-lifetime suspect "
                 f"{g['latest_in_lifetime_suspect_ts'] or '-'}; earliest clean date {g['earliest_clean_date'] or 'n/a'}")
        L.append(f"   informational, NOT suspect: {g['on_the_hour_lines_informational']} on-the-hour timestamps")
    L.append("")
    h = r.get("snapshot_history")
    L.append("6. State-snapshot history: macro values frozen while FRED moved; market_regime UNKNOWN")
    if (u := _unavailable(h)):
        L.append(f"   {u}")
    else:
        L.append(f"   {h['snapshots_read']} snapshots read ({h['unreadable_snapshots']} unreadable); "
                 f"runs need >= {h['min_run_days']} consecutive dates; FRED comparison: {h['fred_comparison']}")
        for sid, v in h["series"].items():
            for run_ in v["frozen_runs"]:
                L.append(f"   FROZEN {sid} ({v['snapshot_key']}) = {run_['value']} {run_['first']}..{run_['last']} "
                         f"({run_['days']} dates; FRED {run_['fred_min']}..{run_['fred_max']})")
            if (v["runs_where_fred_also_flat"] or v["runs_fred_unverifiable"]
                    or v["runs_shorter_than_release_cycle"]):
                L.append(f"   {sid}: not flagged: {len(v['runs_where_fred_also_flat'])} run(s) where the FRED value known "
                         f"then was also flat, {len(v['runs_fred_unverifiable'])} with too little FRED data to compare, "
                         f"{len(v['runs_shorter_than_release_cycle'])} within one {v['frequency']} release cycle")
        u2 = h["market_regime_unknown"]
        L.append(f"   market_regime UNKNOWN: {u2['snapshots']} snapshots on {u2['dates']} dates {u2['date_range'] or '-'}")
        L.append(f"   no flag after {h['no_flag_after_date'] or 'n/a'} ({h['clean_date_note']})")
    L.append("")
    return L


def _fmt_live_record_db_sections(r: Dict[str, Any]) -> List[str]:
    L: List[str] = []
    t = r.get("test_source_rows")
    L.append("7. Rows with source='test' (every table with a source column) and fixture timestamps")
    if (u := _unavailable(t)):
        L.append(f"   {u}")
    else:
        L.append(f"   {t['rows_source_test']} row(s) with source='test'; earliest clean date {t['earliest_clean_date'] or 'n/a'}")
        for tab, v in t["by_table"].items():
            L.append(f"   {tab}.{v['source_column']}: {v['rows_source_test']} test row(s), range {v['test_date_range'] or '-'}, sources {v['sources_top']}")
        mn = t["midnight_or_noon_timestamps_informational"]
        L.append(f"   informational, NOT suspect: exact 00:00:00/12:00:00 timestamps {mn or '-'}")
    L.append("")
    d = r.get("forecast_duplicates")
    L.append("8. forecast_errors duplicate density (rows per symbol/model/horizon/ET day)")
    if (u := _unavailable(d)):
        L.append(f"   {u}")
    else:
        dens = (f"rows per key p95 {d['overall_p95_rows_per_key']:g}, max {d['overall_max_rows_per_key']}"
                if d["overall_max_rows_per_key"] is not None else "rows per key n/a")
        L.append(f"   {d['rows']} rows ({d['rows_skipped_bad_ts']} with bad ts); flagged months (median > {d['threshold']:g}): "
                 f"{d['flagged_months'] or 'none'}; no flag after {d['no_flag_after_month'] or 'n/a'}; {dens}")
        for mon, v in d["months"].items():
            flag = "  <-- flagged" if v["flagged"] else ""
            L.append(f"   {mon}: median {v['median_rows_per_key']:g}, p95 {v['p95_rows_per_key']:g}, max {v['max_rows_per_key']}, excess rows {v['excess_rows']}{flag}")
    L.append("")
    return L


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
        L += _fmt_live_record_file_sections(r)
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
    L.append("4. sizing_cap_events: likely leaked test rows (non-timestamp cycle id, fewer than "
             f"{c.get('min_cycle_rows', '?')} rows, or within {c.get('burst_seconds', '?')}s of another cycle)")
    if not c["available"]:
        L.append(f"   unavailable: {c['reason']}")
    else:
        L.append(f"   {c['total_rows']} rows in {c['cycles']} cycles ({c['rows_without_cycle_id']} without cycle_id, {c['unparseable_cycle_ids']} unparseable cycle ids)")
        L.append(f"   likely test: {c['likely_test_rows']} rows in {c['likely_test_cycles']} cycles {c['likely_test_cycles_by_reason']}; symbols {c['likely_test_symbols'] or '-'}; time {c['likely_test_time_range'] or '-'}")
        L.append(f"   plausible real: {c['plausible_real_rows']} rows")
    L.append("")
    L += _fmt_live_record_file_sections(r)
    L += _fmt_live_record_db_sections(r)
    L.append("Nothing was changed. Findings are reports only; cleanup is a separate, explicit step.")
    return L


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--json", action="store_true", help="print machine-readable JSON")
    p.add_argument("--db", help="SQLite file to read (default: the configured DATABASE_URL)")
    p.add_argument("--log-dir", action="append", default=[],
                   help="extra directory to scan for daemon logs (repeatable)")
    p.add_argument("--burst-seconds", type=float, default=60.0)
    p.add_argument("--min-cycle-rows", type=int, default=10,
                   help="cap-audit cycles with fewer rows are reported as likely test rows")
    p.add_argument("--out", help="also write the JSON manifest to this path (the only file the script "
                                 "ever writes; nothing is written unless you pass it)")
    p.add_argument("--frozen-min-run", type=int, default=5,
                   help="snapshot macro values identical across this many consecutive dates are flagged")
    p.add_argument("--lifetime-start", default=PLATFORM_START,
                   help="risk-gate lines stamped before this date are outside the platform's lifetime")
    args = p.parse_args(argv)

    from settings import settings

    if args.db:
        db_path: Optional[str] = args.db
    else:
        from db_config import resolve_database_url, sqlite_file_path

        db_path = sqlite_file_path(resolve_database_url())
    dirs = [Path(d) for d in args.log_dir]
    main_root = _main_checkout_root(_REPO_ROOT)
    for d in (getattr(settings, "OUTPUT_DIR", None), _REPO_ROOT / "output",
              main_root / "output" if main_root else None,
              Path(settings.LOCAL_DATA_ROOT) / "logs"):
        if d is not None:
            dirs.append(Path(d))
    report = run(db_path, dirs, args.burst_seconds, min_cycle_rows=args.min_cycle_rows,
                 frozen_min_run=args.frozen_min_run, lifetime_start=args.lifetime_start)
    if args.out:
        try:
            Path(args.out).write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
        except OSError as exc:
            print(f"could not write manifest {args.out}: {exc}", file=sys.stderr)
    if args.json:
        print(json.dumps(report, indent=2, default=str))
    else:
        print("\n".join(format_report(report)))
    return 2 if "db_error" in report else 0


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
