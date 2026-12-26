"""
forecasting/forecast_band_shadow.py
===================================
F2's live shadow (``docs/experiments/f2_bands.md``): each night, store an
adaptive conformal (ACI) band beside the day's published Monte Carlo band, and
later the outcome. **Measurement only**: nothing reads it to size, trade or
publish, and it confirms the replay rather than deciding anything.

Rules
-----
* The forecast ledger (``forecast_errors``) is opened **read-only**. All writes
  go to the two tables here, in the forecast shadow database
  (``db_config.resolve_lab_forecast_shadow_database_url``).
* ``d`` is the last NYSE session before the ET date of the run. Rows for ``d``
  are written only before 09:30 ET of the next session, never later (no
  backfill), and only from :data:`SHADOW_START`.
* The raw band is recovered from the ledger row: ``c = (ln L + ln U) / 2``
  (the median moved by the dividend shift) and
  ``sd = (ln U - ln L) / (2 * Z90 * band_scale)``. The ACI band is
  ``exp(c -/+ z(alpha/2) * sd)``.
* Before ``d`` is stamped, every earlier band that fell due strictly before
  ``d`` (``forecast_day + BDay(h)``, the tracker's own due date) and whose
  outcome the ledger now has updates that name's alpha, in due order.
* The outcome is ``actual_price_raw`` (the price move, what the band is about).
  Its ratio to ``actual_price`` (total-return, expressed in the forecast day's
  share scale) must be inside :data:`SCALE_RATIO_BOUNDS`, else the row is
  ``scale_break`` and never scored. The bounds are wide on the upper side too:
  ``actual_price_raw`` is often the due day's live price and ``actual_price``
  is rescaled by ``origin / reference close``, so the two differ by ordinary
  intraday and after-hours moves in both directions. A split is visible here
  only when the tracker rescaled the row.
"""
from __future__ import annotations

import logging
import math
import sqlite3
import statistics
from datetime import date, datetime, time, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from validation import lab_forecast as lf

logger = logging.getLogger(__name__)

#: No forecast day before this is ever written: the replay's sample ends 2026.
SHADOW_START = date(2027, 1, 1)
HORIZONS = (lf.F2_HORIZON, lf.F2_EXPLORATORY_HORIZON)
#: ``actual_price_raw / actual_price`` outside this is a different share scale
#: (split), not an outcome. Below 1: dividends paid in the window.
SCALE_RATIO_BOUNDS = (0.80, 1.25)
#: Matured non-overlapping 10-day bands the study wants per dividend group.
TARGET_BANDS = 250

_MODEL = "monte_carlo"
_ET = ZoneInfo("America/New_York")
_OPEN = time(9, 30)
_NORMAL = statistics.NormalDist()

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS band_calibration (
        symbol TEXT NOT NULL, horizon INTEGER NOT NULL, alpha REAL NOT NULL,
        n_updates INTEGER NOT NULL, as_of_day TEXT, updated_at TEXT,
        PRIMARY KEY (symbol, horizon))""",
    """CREATE TABLE IF NOT EXISTS band_shadow (
        symbol TEXT NOT NULL, horizon INTEGER NOT NULL, forecast_day TEXT NOT NULL,
        ledger_id INTEGER, mc_lower REAL, mc_upper REAL, band_scale REAL,
        aci_lower REAL, aci_upper REAL, aci_alpha REAL, stamped_at TEXT,
        outcome REAL, outcome_status TEXT NOT NULL DEFAULT 'pending', outcome_at TEXT,
        aci_miss INTEGER, mc_miss INTEGER,
        PRIMARY KEY (symbol, horizon, forecast_day))""",
)


def _utcnow() -> datetime:
    return datetime.now(timezone.utc)


def stamp_day(now: datetime) -> Optional[date]:
    """The session whose rows may be written at ``now``, or None: before
    :data:`SHADOW_START`, at or after 09:30 ET of the session that follows it,
    or with no holiday calendar (fail closed)."""
    from shared.market_hours import is_nyse_trading_day, nyse_session_after

    local = now.astimezone(_ET)
    day = local.date()
    for _ in range(10):
        day -= timedelta(days=1)
        trading = is_nyse_trading_day(day)
        if trading is None:
            return None
        if trading:
            break
    else:
        return None
    if day < SHADOW_START:
        return None
    following = nyse_session_after(day, 1)
    if following is None or local >= datetime.combine(following, _OPEN, tzinfo=_ET):
        return None
    return day


def due_day(forecast_day: str, horizon: int) -> pd.Timestamp:
    """``forecast_tracker``'s due date: business days, holidays included."""
    return pd.Timestamp(forecast_day) + pd.offsets.BDay(int(horizon))


def _num(value: Any) -> Optional[float]:
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) and v > 0 else None


def aci_band(lower: Any, upper: Any, scale: Any, alpha: float) -> Optional[tuple]:
    """``(aci_lower, aci_upper, k)`` from a ledger band, or None when unusable."""
    lo, hi = _num(lower), _num(upper)
    k = 1.0 if scale is None else _num(scale)
    if lo is None or hi is None or k is None or hi <= lo:
        return None
    sd = (math.log(hi) - math.log(lo)) / (2.0 * lf.Z90 * k)
    if sd < lf.DEGENERATE_STD:
        return None
    c = (math.log(hi) + math.log(lo)) / 2.0
    z = _NORMAL.inv_cdf(1.0 - alpha / 2.0)
    return math.exp(c - z * sd), math.exp(c + z * sd), k


def _ledger_path() -> str:
    """The file the tracker itself would open (nothing is opened here)."""
    from forecasting.forecast_tracker import ForecastTracker

    return ForecastTracker(readonly=True)._db_path


def shadow_db_path() -> tuple:
    """``(path, None)`` or ``(None, reason)``."""
    from db_config import resolve_lab_forecast_shadow_database_url, sqlite_file_path

    url, reason = resolve_lab_forecast_shadow_database_url()
    if url is None:
        return None, reason
    path = sqlite_file_path(url)
    if path is None:
        return None, "forecast shadow database is not a SQLite file"
    return path, None


def _connect_ledger(path: str) -> sqlite3.Connection:
    from db_config import sqlite_readonly_uri

    conn = sqlite3.connect(sqlite_readonly_uri(str(path)), uri=True, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


def _ledger_columns(conn: sqlite3.Connection) -> set:
    from forecasting.forecast_tracker import ledger_columns

    return ledger_columns(conn)


def _day_rows(ledger: sqlite3.Connection, cols: set, day: str) -> Dict[tuple, sqlite3.Row]:
    """The latest ``monte_carlo`` row per (symbol, horizon) of ``day``."""
    scale = "band_scale" if "band_scale" in cols else "NULL"
    reason = "unscorable_reason" if "unscorable_reason" in cols else "NULL"
    marks = ",".join("?" for _ in HORIZONS)
    rows = ledger.execute(
        f"SELECT id, symbol, horizon_days, forecast_lower, forecast_upper, {scale} AS band_scale, "  # nosec B608
        f"{reason} AS unscorable_reason, actual_price FROM forecast_errors "
        f"WHERE model_name = ? AND forecast_day = ? AND horizon_days IN ({marks}) ORDER BY forecast_ts, id",
        (_MODEL, day, *HORIZONS),
    ).fetchall()
    return {(r["symbol"], int(r["horizon_days"])): r for r in rows}


def _outcomes(ledger: sqlite3.Connection, cols: set, ids: List[int]) -> Dict[int, sqlite3.Row]:
    raw = "actual_price_raw" if "actual_price_raw" in cols else "NULL"
    reason = "unscorable_reason" if "unscorable_reason" in cols else "NULL"
    out: Dict[int, sqlite3.Row] = {}
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        marks = ",".join("?" for _ in chunk)
        for r in ledger.execute(
            f"SELECT id, symbol, model_name, horizon_days, forecast_day, actual_price, "  # nosec B608
            f"{raw} AS actual_price_raw, {reason} AS unscorable_reason "
            f"FROM forecast_errors WHERE id IN ({marks})", chunk,
        ):
            out[r["id"]] = r
    return out


def _consume(shadow: sqlite3.Connection, ledger: sqlite3.Connection, cols: set, day: date,
             stamped_at: str) -> Dict[str, int]:
    """Record the outcomes that fell due before ``day`` and move each alpha."""
    counts = {"scored": 0, "scale_break": 0, "unscorable": 0}
    cutoff = pd.Timestamp(day)
    pending = [
        r for r in shadow.execute(
            "SELECT symbol, horizon, forecast_day, ledger_id, mc_lower, mc_upper, aci_lower, aci_upper "
            "FROM band_shadow WHERE outcome_status = 'pending' AND forecast_day < ?", (day.isoformat(),))
        if due_day(r["forecast_day"], r["horizon"]) < cutoff
    ]
    pending.sort(key=lambda r: (r["symbol"], r["horizon"], due_day(r["forecast_day"], r["horizon"]),
                                r["forecast_day"]))
    found = _outcomes(ledger, cols, [r["ledger_id"] for r in pending])
    for r in pending:
        row = found.get(r["ledger_id"])
        if row is None or (row["symbol"], row["model_name"], int(row["horizon_days"]), row["forecast_day"]) != (
                r["symbol"], _MODEL, r["horizon"], r["forecast_day"]):
            continue
        key = (r["symbol"], r["horizon"], r["forecast_day"])
        total, price = _num(row["actual_price"]), _num(row["actual_price_raw"])
        status = None
        if row["unscorable_reason"] is not None:
            status = "unscorable"
        elif total is None or price is None:
            continue
        elif not SCALE_RATIO_BOUNDS[0] <= price / total <= SCALE_RATIO_BOUNDS[1]:
            status = "scale_break"
        if status is not None:
            shadow.execute("UPDATE band_shadow SET outcome_status = ?, outcome_at = ? "
                           "WHERE symbol = ? AND horizon = ? AND forecast_day = ?", (status, stamped_at, *key))
            counts[status] += 1
            continue
        aci_miss = int(not r["aci_lower"] <= price <= r["aci_upper"])
        mc_miss = int(not r["mc_lower"] <= price <= r["mc_upper"])
        shadow.execute(
            "UPDATE band_shadow SET outcome = ?, outcome_status = 'scored', outcome_at = ?, aci_miss = ?, "
            "mc_miss = ? WHERE symbol = ? AND horizon = ? AND forecast_day = ?",
            (price, stamped_at, aci_miss, mc_miss, *key))
        alpha = shadow.execute("SELECT alpha FROM band_calibration WHERE symbol = ? AND horizon = ?",
                               key[:2]).fetchone()["alpha"]
        alpha = min(lf.ACI_BOUNDS[1], max(lf.ACI_BOUNDS[0],
                                          alpha + lf.ACI_GAMMA * ((1.0 - lf.NOMINAL) - aci_miss)))
        shadow.execute("UPDATE band_calibration SET alpha = ?, n_updates = n_updates + 1, as_of_day = ?, "
                       "updated_at = ? WHERE symbol = ? AND horizon = ?",
                       (alpha, day.isoformat(), stamped_at, *key[:2]))
        counts["scored"] += 1
    return counts


def _stamp(shadow: sqlite3.Connection, rows: Dict[tuple, sqlite3.Row], day: date, stamped_at: str) -> Dict[str, int]:
    counts = {"stamped": 0, "skipped": 0}
    iso = day.isoformat()
    for (symbol, horizon), row in sorted(rows.items()):
        if shadow.execute("SELECT 1 FROM band_shadow WHERE symbol = ? AND horizon = ? AND forecast_day = ?",
                          (symbol, horizon, iso)).fetchone():
            continue
        state = shadow.execute("SELECT alpha FROM band_calibration WHERE symbol = ? AND horizon = ?",
                               (symbol, horizon)).fetchone()
        alpha = state["alpha"] if state else 1.0 - lf.NOMINAL
        band = aci_band(row["forecast_lower"], row["forecast_upper"], row["band_scale"], alpha)
        # A row whose outcome is already known is not an ex-ante band.
        if band is None or row["unscorable_reason"] is not None or row["actual_price"] is not None:
            counts["skipped"] += 1
            continue
        shadow.execute(
            "INSERT INTO band_shadow (symbol, horizon, forecast_day, ledger_id, mc_lower, mc_upper, band_scale, "
            "aci_lower, aci_upper, aci_alpha, stamped_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (symbol, horizon, iso, row["id"], float(row["forecast_lower"]), float(row["forecast_upper"]),
             band[2], band[0], band[1], alpha, stamped_at))
        shadow.execute(
            "INSERT INTO band_calibration (symbol, horizon, alpha, n_updates, as_of_day, updated_at) "
            "VALUES (?, ?, ?, 0, ?, ?) ON CONFLICT(symbol, horizon) DO UPDATE SET as_of_day = excluded.as_of_day",
            (symbol, horizon, alpha, iso, stamped_at))
        counts["stamped"] += 1
    return counts


def run_shadow(*, clock: Callable[[], datetime] = _utcnow, ledger_path: Optional[Path] = None,
               shadow_path: Optional[Path] = None) -> Dict[str, Any]:
    """One night's pass, in one transaction. ``{"day": None, "reason": ...}``
    when nothing may be written; else counts. Raises on a database error
    (nothing is committed)."""
    now = clock()
    day = stamp_day(now)
    if day is None:
        return {"day": None, "reason": "outside the writing window"}
    ledger_file = Path(ledger_path or _ledger_path())
    if not ledger_file.exists():
        return {"day": None, "reason": "no forecast ledger"}
    if shadow_path is None:
        shadow_path, reason = shadow_db_path()
        if shadow_path is None:
            return {"day": None, "reason": reason, "error": True}
    Path(shadow_path).parent.mkdir(parents=True, exist_ok=True)

    ledger = _connect_ledger(str(ledger_file))
    try:
        shadow = sqlite3.connect(str(shadow_path), timeout=30, isolation_level=None)
        try:
            shadow.row_factory = sqlite3.Row
            shadow.execute("BEGIN IMMEDIATE")
            for statement in _SCHEMA:
                shadow.execute(statement)
            cols = _ledger_columns(ledger)
            stamped_at = now.astimezone(timezone.utc).isoformat()
            counts = _consume(shadow, ledger, cols, day, stamped_at)
            counts.update(_stamp(shadow, _day_rows(ledger, cols, day.isoformat()), day, stamped_at))
            # The open may have passed while this ran.
            if stamp_day(clock()) != day:
                shadow.execute("ROLLBACK")
                return {"day": None, "reason": "the next session opened before the commit"}
            shadow.execute("COMMIT")
        finally:
            shadow.close()  # an open transaction is rolled back
    finally:
        ledger.close()
    return {"day": day.isoformat(), **counts}


def scheduler_stage(scheduler: Any, *, clock: Callable[[], datetime] = _utcnow,
                    ledger_path: Optional[Path] = None, shadow_path: Optional[Path] = None) -> List[Any]:
    """The nightly lab-pass stage. Silent on a dry run and outside the writing
    window; a failure is one error event, never an exception."""
    if getattr(scheduler, "dry_run", False) or scheduler.now_utc.astimezone(_ET).date() <= SHADOW_START:
        return []
    from scripts.lab_scheduler import Event

    try:
        out = run_shadow(clock=clock, ledger_path=ledger_path, shadow_path=shadow_path)
    except Exception as exc:  # noqa: BLE001 -- measurement only, never fails the pass
        logger.error("forecast band shadow failed: %s", exc, exc_info=True)
        return [Event("f2_bands", "error", f"band shadow: {type(exc).__name__}: {exc}")]
    if out.get("error"):
        return [Event("f2_bands", "error", f"band shadow: {out['reason']}")]
    if out["day"] is None:
        return []
    detail = (f"band shadow {out['day']}: {out['stamped']} bands stamped, {out['skipped']} rows unusable, "
              f"{out['scored']} outcomes recorded, {out['scale_break']} scale breaks")
    return [Event("f2_bands", "shadow", detail, push=False)]


def progress(conn: sqlite3.Connection) -> Dict[str, Any]:
    """Counts only. The dividend group of a live band is not stored, so the
    distance to :data:`TARGET_BANDS` is for all groups together."""
    from forecasting.forecast_tracker import count_non_overlapping_outcomes

    horizons: Dict[str, Dict[str, int]] = {}
    for h in HORIZONS:
        by_status = dict(conn.execute(
            "SELECT outcome_status, COUNT(*) FROM band_shadow WHERE horizon = ? GROUP BY outcome_status", (h,)))
        days: Dict[str, List[str]] = {}
        for symbol, day in conn.execute(
                "SELECT symbol, forecast_day FROM band_shadow WHERE horizon = ? AND outcome_status = 'scored'", (h,)):
            days.setdefault(symbol, []).append(day)
        independent = sum(count_non_overlapping_outcomes(d, h) for d in days.values())
        rows, n_days, symbols = conn.execute(
            "SELECT COUNT(*), COUNT(DISTINCT forecast_day), COUNT(DISTINCT symbol) FROM band_shadow "
            "WHERE horizon = ?", (h,)).fetchone()
        horizons[str(h)] = {
            "rows": rows, "days": n_days, "symbols": symbols,
            "matured": by_status.get("scored", 0), "pending": by_status.get("pending", 0),
            "scale_breaks": by_status.get("scale_break", 0), "unscorable": by_status.get("unscorable", 0),
            "non_overlapping_matured": independent,
        }
        if h == lf.F2_HORIZON:
            horizons[str(h)]["bands_to_target_all_groups"] = max(0, TARGET_BANDS - independent)
    return {"horizons": horizons, "target_bands_per_group": TARGET_BANDS}
