"""Warn-only check: do a symbol's adjusted and as-traded prices disagree?

Plan: ``.claude/eod_price_jump_warning_implementation_plan.md``. FMP's
``dividend-adjusted`` history has false one-day jumps around some spin-offs,
mergers and special payouts (FIS on 2008-07-03: +421% adjusted, while the
as-traded price went from $20.36 to $20.14). The lab computes every return from
the adjusted series, so ``data/eod_bar_store.py`` runs this after each job, logs
the days that disagree in ``eod_jump_log`` and pushes one alert for new, liquid
ones. It never changes a price, a manifest, a target or an order.

A day is flagged when all three hold (``la`` / ``lw``: log returns of the
adjusted / as-traded close between consecutive stored bars):

1. ``|la| > ln 1.10``;
2. ``|la - lw| > ln 1.05`` plus the most that rounding the two adjusted closes to
   the cent can add;
3. ``exp(la - lw)`` is not within 2% of a common split ratio or its inverse.

It is **liquid** (alert-worthy) when the previous as-traded close is at least $5
and the median dollar volume of the 60 sessions before the day (at least 50 of them
measured) is at least $20M.

A missing, zero or non-finite input is "not measured": never flagged and never
counted as clean. Known misses (a disagreement of almost exactly 2:1, a bad print
in both series, moves under 10%): ``docs/FMP_INTEGRATION.md`` section 33.

What still has to be checked, and what still has to be pushed, is stored
(``eod_jump_checked.pending``, ``eod_jump_log.alert_due``), so a failed or killed
job loses neither.

The finder is pure. The table helpers take an open connection; the caller owns
the transaction.
"""
from __future__ import annotations

import math
import sqlite3
from typing import Any, Dict, Iterable, List, Optional, Tuple

import numpy as np
import pandas as pd

#: Rule 1: the adjusted close must move by more than this.
MIN_ADJ_MOVE = 0.10
#: Rule 2: the two series must disagree by more than this (plus the rounding term).
MIN_DISAGREEMENT = 0.05
#: Rule 3: a disagreement this close to a split ratio is read as that split.
SPLIT_TOL = 0.02
SPLIT_RATIOS = (1.5, 2, 2.5, 3, 4, 5, 6, 7, 8, 10, 12, 15, 20, 25, 30, 50)
#: FMP's adjusted prices carry two decimals, so each is off by up to half a cent.
HALF_CENT = 0.005
#: Alert-worthy: previous as-traded close and trailing median dollar volume.
MIN_LIQUID_PRICE = 5.0
MIN_LIQUID_DOLLAR_VOLUME = 20_000_000.0
#: The window before the day, and how many of its sessions must be measured (one
#: missing or zero volume must not hide a case).
LIQUIDITY_SESSIONS = 60
LIQUIDITY_MIN_SESSIONS = 50
#: A top-up re-checks this many sessions; an old case of a newly added symbol is
#: recorded silently, one inside this window alerts.
RECENT_SESSIONS = 30
#: Names listed in one alert or log line.
MAX_NAMES = 10

DDL = (
    """
    CREATE TABLE IF NOT EXISTS eod_jump_log (
        symbol         TEXT NOT NULL,
        date           TEXT NOT NULL,
        adj_return     REAL NOT NULL,
        raw_return     REAL NOT NULL,
        liquid         INTEGER,
        first_seen_utc TEXT NOT NULL,
        job            TEXT,
        alerted        INTEGER NOT NULL DEFAULT 0,
        alert_due      INTEGER NOT NULL DEFAULT 0,
        resolved_utc   TEXT,
        PRIMARY KEY (symbol, date)
    ) WITHOUT ROWID
    """,
    # Per symbol: the shared bar it was checked through (NULL: never), and what a
    # bar write still owes: '' (the tail), 'whole' or 'new' (newly added). No row:
    # never checked, so the first check is a silent whole-history baseline.
    """
    CREATE TABLE IF NOT EXISTS eod_jump_checked (
        symbol      TEXT NOT NULL PRIMARY KEY,
        through     TEXT,
        pending     TEXT NOT NULL DEFAULT '',
        checked_utc TEXT
    ) WITHOUT ROWID
    """,
)

_SPLIT_LOGS = np.log(np.array(sorted({float(r) for r in SPLIT_RATIOS} | {1.0 / r for r in SPLIT_RATIOS})))
_CASE_FIELDS = ("symbol", "date", "adj_return", "raw_return", "liquid", "first_seen_utc", "job", "alerted",
                "resolved_utc")


def _positive(s: pd.Series, index: pd.DatetimeIndex) -> np.ndarray:
    """``s`` on ``index`` with every missing, non-finite, zero or negative value NaN."""
    v = s.reindex(index).to_numpy(dtype="float64")
    return np.where(np.isfinite(v) & (v > 0), v, np.nan)


def find_mismatches(adj: pd.Series, raw: pd.Series, volume: pd.Series) -> pd.DataFrame:
    """One row per date either close is stored on, from ``adj`` / ``raw`` closes and
    the as-traded share ``volume``.

    Columns: ``measured`` and ``flagged`` (bool), ``adj_return`` / ``raw_return``
    (simple returns, NaN when not measured) and ``liquid`` (1.0, 0.0, or NaN when
    not measurable). A row uses nothing dated after it."""
    index = pd.DatetimeIndex(adj.index.union(raw.index)).sort_values()
    a, w = _positive(adj, index), _positive(raw, index)
    # An adjusted price that rounding could have taken from zero has no usable return.
    a = np.where(a > HALF_CENT, a, np.nan)
    la, lw = np.full(len(index), np.nan), np.full(len(index), np.nan)
    la[1:], lw[1:] = np.diff(np.log(a)), np.diff(np.log(w))
    off = -np.log1p(-HALF_CENT / a)  # the larger of the two log errors half a cent can make
    rounding = np.full(len(index), np.nan)
    rounding[1:] = off[1:] + off[:-1]
    gap = la - lw
    measured = np.isfinite(la) & np.isfinite(lw)
    with np.errstate(invalid="ignore"):  # NaN compares False: not measured is never flagged
        ratio_off = np.abs(np.expm1(gap[:, None] - _SPLIT_LOGS[None, :])).min(axis=1)
        flagged = (measured & (np.abs(la) > math.log1p(MIN_ADJ_MOVE))
                   & (np.abs(gap) > math.log1p(MIN_DISAGREEMENT) + rounding) & (ratio_off > SPLIT_TOL))
    prev_close = pd.Series(w, index=index).shift(1)
    dollars = pd.Series(w * _positive(volume, index), index=index)
    median = dollars.rolling(LIQUIDITY_SESSIONS, min_periods=LIQUIDITY_MIN_SESSIONS).median().shift(1)
    liquid = ((prev_close >= MIN_LIQUID_PRICE) & (median >= MIN_LIQUID_DOLLAR_VOLUME)).astype("float64")
    # Too cheap is "not liquid" whatever the volume; otherwise both must be measured.
    unknown = prev_close.isna() | (median.isna() & (prev_close >= MIN_LIQUID_PRICE))
    return pd.DataFrame({"measured": measured, "flagged": flagged, "adj_return": np.expm1(la),
                         "raw_return": np.expm1(lw), "liquid": liquid.mask(unknown)}, index=index)


# ---------------------------------------------------------------------------
# The two tables (the caller owns the connection and the transaction)
# ---------------------------------------------------------------------------

def mark_pending(conn: sqlite3.Connection, symbol: str, *, cold: bool) -> None:
    """Note that ``symbol``'s stored bars changed beyond the tail. Call inside the
    bar write's own transaction. ``cold``: the symbol-variant was fetched for the
    first time. A newly added symbol never checked stays 'new'; any other row
    becomes 'whole'. With no row, only ``cold`` writes one."""
    change = "pending = CASE WHEN pending = 'new' AND through IS NULL THEN 'new' ELSE 'whole' END"
    if cold:
        conn.execute("INSERT INTO eod_jump_checked (symbol, pending) VALUES (?, 'new') "
                     f"ON CONFLICT(symbol) DO UPDATE SET {change}", (symbol,))  # nosec B608 - a constant
    else:
        conn.execute(f"UPDATE eod_jump_checked SET {change} WHERE symbol = ?", (symbol,))  # nosec B608 - a constant


def check_state(conn: sqlite3.Connection, symbol: str) -> Optional[Tuple[Optional[str], str]]:
    """``(through, pending)``, or None when ``symbol`` has no row."""
    row = conn.execute("SELECT through, pending FROM eod_jump_checked WHERE symbol = ?", (symbol,)).fetchone()
    return (row[0], row[1]) if row else None


def record(conn: sqlite3.Connection, symbol: str, days: pd.DataFrame, *, through: str, now_utc: str,
           job: Optional[str], alert_from: Optional[str]) -> List[Dict[str, Any]]:
    """Write one symbol's checked ``days`` (:func:`find_mismatches` rows), clear
    its ``pending`` mark and return its NEW cases.

    A liquid new case dated on or after ``alert_from`` is marked ``alert_due``
    (``None``: a baseline, nothing alerts). A stored case that is measured and no
    longer flagged gets ``resolved_utc``; one that cannot be measured now stays
    open; one that comes back is reopened without a second alert. No row is ever
    deleted."""
    new: List[Dict[str, Any]] = []
    stored: Dict[str, Optional[str]] = {}
    if not days.empty:
        first = days.index[0].strftime("%Y-%m-%d")
        stored = dict(conn.execute(
            "SELECT date, resolved_utc FROM eod_jump_log WHERE symbol = ? AND date >= ?", (symbol, first)).fetchall())
        for ts, row in days[days["flagged"]].iterrows():
            day = ts.strftime("%Y-%m-%d")
            liquid = None if pd.isna(row["liquid"]) else int(row["liquid"])
            adj_r, raw_r = float(row["adj_return"]), float(row["raw_return"])
            if day in stored:
                conn.execute("UPDATE eod_jump_log SET adj_return = ?, raw_return = ?, liquid = ?, "
                             "resolved_utc = NULL WHERE symbol = ? AND date = ?", (adj_r, raw_r, liquid, symbol, day))
                continue
            due = bool(liquid) and alert_from is not None and day >= alert_from
            conn.execute("INSERT INTO eod_jump_log (symbol, date, adj_return, raw_return, liquid, first_seen_utc, "
                         "job, alert_due) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                         (symbol, day, adj_r, raw_r, liquid, now_utc, job, int(due)))
            new.append({"symbol": symbol, "date": day, "adj_return": adj_r, "raw_return": raw_r, "liquid": liquid})
        clean = set(days.index[days["measured"] & ~days["flagged"]].strftime("%Y-%m-%d"))
        for day, resolved in stored.items():
            if resolved is None and day in clean:
                conn.execute("UPDATE eod_jump_log SET resolved_utc = ? WHERE symbol = ? AND date = ?",
                             (now_utc, symbol, day))
    conn.execute("INSERT INTO eod_jump_checked (symbol, through, checked_utc) VALUES (?, ?, ?) "
                 "ON CONFLICT(symbol) DO UPDATE SET through = excluded.through, pending = '', "
                 "checked_utc = excluded.checked_utc", (symbol, through, now_utc))
    return new


def due_alerts(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    """Open cases still to be pushed, newest first."""
    rows = conn.execute(
        f"SELECT {', '.join(_CASE_FIELDS)} FROM eod_jump_log "  # nosec B608 - column names are the _CASE_FIELDS constant
        "WHERE alert_due = 1 AND resolved_utc IS NULL ORDER BY date DESC, symbol").fetchall()
    return [dict(zip(_CASE_FIELDS, r)) for r in rows]


def mark_alerted(conn: sqlite3.Connection, pushed: List[Dict[str, Any]]) -> None:
    conn.executemany("UPDATE eod_jump_log SET alerted = 1, alert_due = 0 WHERE symbol = ? AND date = ?",
                     [(c["symbol"], c["date"]) for c in pushed])


def _has_table(conn: sqlite3.Connection, name: str) -> bool:
    return conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (name,)).fetchone() is not None


def coverage(conn: sqlite3.Connection) -> Dict[str, Any]:
    """How much has been checked, so an empty report is not read as a clean one.
    Read-only; no table yet is nothing checked."""
    out: Dict[str, Any] = {"checked": 0, "latest_checked_utc": None, "pending": 0, "open_unmeasured": 0}
    if _has_table(conn, "eod_jump_checked"):
        out["checked"], out["latest_checked_utc"], out["pending"] = conn.execute(
            "SELECT COUNT(checked_utc), MAX(checked_utc), COALESCE(SUM(pending != ''), 0) "
            "FROM eod_jump_checked").fetchone()
    if _has_table(conn, "eod_jump_log"):
        out["open_unmeasured"] = conn.execute(
            "SELECT COUNT(*) FROM eod_jump_log WHERE liquid IS NULL AND resolved_utc IS NULL").fetchone()[0]
    return out


def cases(conn: sqlite3.Connection, *, since: Optional[str] = None, open_liquid_only: bool = True,
          symbols: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """Recorded cases, newest first. Read-only; no table yet is no case."""
    if not _has_table(conn, "eod_jump_log"):
        return []
    rows = conn.execute(
        f"SELECT {', '.join(_CASE_FIELDS)} FROM eod_jump_log WHERE (? IS NULL OR date >= ?) "  # nosec B608 - column names are the _CASE_FIELDS constant
        "AND (? = 0 OR (liquid = 1 AND resolved_utc IS NULL)) ORDER BY date DESC, symbol",
        (since, since, int(open_liquid_only))).fetchall()
    wanted = None if symbols is None else set(symbols)
    return [dict(zip(_CASE_FIELDS, r)) for r in rows if wanted is None or r[0] in wanted]


# ---------------------------------------------------------------------------
# Text
# ---------------------------------------------------------------------------

def case_text(case: Dict[str, Any]) -> str:
    return (f"{case['symbol']} {case['date']} (adjusted {case['adj_return']:+.1%}, "
            f"as traded {case['raw_return']:+.1%})")


def list_text(found: List[Dict[str, Any]]) -> str:
    """At most :data:`MAX_NAMES` cases, then ``+N more``."""
    more = len(found) - MAX_NAMES
    return "; ".join(case_text(c) for c in found[:MAX_NAMES]) + (f"; +{more} more" if more > 0 else "")


def coverage_text(cov: Dict[str, Any], *, everything: bool) -> str:
    parts = [f"{cov['checked']:,} symbol(s) checked, latest {cov['latest_checked_utc'][:10]}"
             if cov["checked"] else "not checked yet"]
    if cov["pending"]:
        parts.append(f"{cov['pending']:,} waiting for a check")
    if cov["open_unmeasured"]:
        parts.append(f"{cov['open_unmeasured']:,} open case(s) with liquidity not measured"
                     + ("" if everything else " (--all)"))
    return "; ".join(parts)


def report_text(found: List[Dict[str, Any]], cov: Dict[str, Any], *, everything: bool) -> str:
    lines = [coverage_text(cov, everything=everything)]
    if not cov["checked"] and not found:  # no "0 days" line: nothing was looked at
        return lines[0]
    kind = "recorded" if everything else "open, liquid"
    lines.append(f"{len(found)} {kind} day(s) where adjusted and as-traded prices disagree"
                 + (" (check them; not every one is wrong)" if found else ""))
    for c in found:
        liquid = {1: "liquid", 0: "not liquid"}.get(c["liquid"], "liquidity not measured")
        state = f"resolved {c['resolved_utc'][:10]}" if c["resolved_utc"] else "open"
        lines.append(f"  {case_text(c)}: {liquid}, {state}, first seen {c['first_seen_utc'][:10]}"
                     + (", alerted" if c["alerted"] else ""))
    return "\n".join(lines)
