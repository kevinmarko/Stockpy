"""Fill what happened 5, 20 and 60 sessions after each logged advisory call.

The outcome side of the advice scorecard. Reads
``AdviceCallStore.pending_fills()`` and, with the same helpers the entry-decision
job uses (``scripts/fill_entry_decision_outcomes.py`` has the full alignment
rules), measures the stock and SPY from the close of the call's ``session_date``
to the close exactly 5, 20 and 60 NYSE sessions later. Both use the stored
dividend-adjusted closes, so dividends count on both sides.

* A horizon resolves only once its target session is strictly before today (ET)
  and the series has a close on exactly the base and the target session. A gap
  leaves it empty: never skipped over, never 0.
* A symbol whose stored bars stop short (it left the universe) is topped up, at
  most ``MAX_TOP_UP`` symbols a run so one run can't flood the data provider; the
  rest wait for the next run. Without this, only names that stayed in the
  universe would be scored.
* Status: ``filled``, ``pending``, ``no_bars`` (final: still unmeasured more than
  5 sessions past the 60-session horizon) or ``not_a_session`` (final).
* Only rows that changed are written. Stored values are never replaced.

Runs inside the daily ``scripts/fill_entry_decision_outcomes.py`` job, so no new
schedule is needed; it can also be run alone:

Usage: python scripts/fill_advice_outcomes.py [--dry-run] [--no-fetch] [--json]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from data.advice_call_store import HORIZONS, OUTCOME_COLUMNS  # noqa: E402
from execution.entry_decision_stats import NO_BARS_GRACE_SESSIONS, clean_closes  # noqa: E402
from scripts.fill_entry_decision_outcomes import (  # noqa: E402
    SPY,
    _covers,
    _today_et,
    close_series,
    needed_sessions,
    session_calendar,
)

logger = logging.getLogger("fill_advice_outcomes")

MAX_TOP_UP = 80


def window_returns(closes: pd.Series, days: pd.DatetimeIndex, sessions: pd.DatetimeIndex,
                   today: pd.Timestamp) -> Dict[int, np.ndarray]:
    """Horizon -> return per day in ``days``, NaN where it is not measurable yet
    (or ever). The vectorised form of ``entry_decision_stats.forward_window_returns``;
    ``tests/test_fill_advice_outcomes.py`` holds the two equal."""
    pos = sessions.get_indexer(days)
    base = closes.reindex(days).to_numpy(dtype=float)
    out: Dict[int, np.ndarray] = {}
    for h in HORIZONS:
        ret = np.full(len(days), np.nan)
        due = np.flatnonzero((pos >= 0) & (pos + h < len(sessions)))
        due = due[np.asarray(sessions[pos[due] + h] < today)]
        if len(due):
            ret[due] = closes.reindex(sessions[pos[due] + h]).to_numpy(dtype=float) / base[due] - 1.0
        out[h] = np.where(np.isfinite(ret), ret, np.nan)
    return out


def _statuses(days: pd.DatetimeIndex, complete: np.ndarray, sessions: pd.DatetimeIndex, from_calendar: bool,
              today: pd.Timestamp) -> List[str]:
    """One status per day (module docstring)."""
    if not len(sessions):
        return ["filled" if c else "pending" for c in complete]
    first, last = sessions.min(), sessions.max()
    is_session = sessions.get_indexer(days) >= 0
    # Without the calendar only a weekend is proof of a closed market.
    closed = ~is_session & (days > first) & (days < last) & (from_calendar | (days.dayofweek >= 5))
    elapsed = sessions.searchsorted(today, side="left") - sessions.searchsorted(days, side="right")
    overdue = (days >= first) & (elapsed > max(HORIZONS) + NO_BARS_GRACE_SESSIONS)
    return list(np.select([complete, closed, overdue], ["filled", "not_a_session", "no_bars"], "pending"))


class _Closes:
    """Stored closes per symbol, read once, plus the bounded top-up."""

    def __init__(self, hist: Any, fetch_hist: Any, lookback: int) -> None:
        self._hist, self._fetch_hist, self._lookback = hist, fetch_hist, lookback
        self._cache: Dict[str, pd.Series] = {}

    def get(self, symbol: str) -> pd.Series:
        if symbol not in self._cache:
            try:
                self._cache[symbol] = clean_closes(close_series(self._hist.read_stored_bars(symbol, self._lookback)))
            except Exception as exc:  # noqa: BLE001 - one bad symbol never aborts the run
                logger.warning("closes for %s unavailable: %s", symbol, exc)
                self._cache[symbol] = clean_closes(None)
        return self._cache[symbol]

    def top_up(self, symbols: Iterable[str]) -> List[str]:
        """Fetch and store the missing bars; returns the symbols that got some."""
        symbols = list(symbols)
        if not symbols:
            return []
        try:
            if self._fetch_hist is None:
                from data.historical_store import HistoricalStore

                self._fetch_hist = HistoricalStore()
            got = self._fetch_hist.get_bars_bulk(symbols, self._lookback) or {}
        except Exception as exc:  # noqa: BLE001 - best effort; stored bars are still used
            logger.warning("bar top-up failed for %d symbol(s): %s", len(symbols), exc)
            return []
        done = []
        for symbol in symbols:
            fresh = clean_closes(close_series(got.get(symbol)))
            if len(fresh):
                self._cache[symbol] = clean_closes(pd.concat([self.get(symbol), fresh]))
                done.append(symbol)
        return done


def run(*, dry_run: bool = False, fetch: bool = True, store: Any = None, hist: Any = None, fetch_hist: Any = None,
        today: Any = None, max_top_up: int = MAX_TOP_UP) -> Dict[str, Any]:
    """One fill pass. ``dry_run`` writes nothing anywhere and never fetches."""
    from data.advice_call_store import AdviceCallStore

    fetch = bool(fetch) and not dry_run
    today_ts = pd.Timestamp(today).normalize() if today is not None else _today_et()
    store = store or AdviceCallStore(readonly=dry_run)
    pend = store.pending_fills()
    summary: Dict[str, Any] = {
        "dry_run": dry_run, "today_et": str(today_ts.date()), "pending_rows": int(len(pend)), "updated": 0,
        "filled": 0, "pending": 0, "no_bars": 0, "not_a_session": 0, "errors": 0,
        "topped_up": 0, "top_up_failed": 0, "top_up_waiting": 0,
    }
    if pend.empty:
        return summary
    if hist is None:
        from data.historical_store import HistoricalStore

        hist = HistoricalStore(readonly=True)
    pend = pend.assign(_day=pd.to_datetime(pend["session_date"], errors="coerce").dt.normalize())
    pend = pend[pend["_day"].notna()]
    closes = _Closes(hist, fetch_hist, int((today_ts - pend["_day"].min()).days + 90))
    if fetch:
        closes.top_up([SPY])
    spy = closes.get(SPY)
    sessions, from_calendar = session_calendar(spy, today_ts)
    groups = {str(sym): grp for sym, grp in pend.groupby("symbol")}

    if fetch:
        short = [s for s, grp in groups.items()
                 if s != SPY and not _covers(closes.get(s), needed_sessions(grp["_day"].unique(), spy, today_ts, HORIZONS))]
        # Rotate the starting point daily, so names that can never be fetched
        # (a delisted ticker) don't use up the limit every run.
        start = (today_ts.toordinal() * max_top_up) % len(short) if len(short) > max_top_up else 0
        batch = (short[start:] + short[:start])[:max_top_up]
        done = closes.top_up(batch)
        summary.update(topped_up=len(done), top_up_failed=len(batch) - len(done),
                       top_up_waiting=len(short) - len(batch))

    fills: List[Dict[str, Any]] = []
    for symbol, grp in groups.items():
        try:
            days = pd.DatetimeIndex(grp["_day"])
            stock, bench = window_returns(closes.get(symbol), days, sessions, today_ts), window_returns(
                spy, days, sessions, today_ts)
            old = grp[OUTCOME_COLUMNS].apply(pd.to_numeric, errors="coerce").to_numpy(dtype=float)
            new = np.column_stack([*(stock[h] for h in HORIZONS), *(bench[h] for h in HORIZONS)])
            merged = np.where(np.isfinite(old), old, new)
            statuses = _statuses(days, np.isfinite(merged).all(axis=1), sessions, from_calendar, today_ts)
            gained = (np.isfinite(merged) & ~np.isfinite(old)).any(axis=1)
            for i, (row_id, was) in enumerate(zip(grp["id"], grp["fill_status"])):
                summary[statuses[i]] += 1
                if gained[i] or was != statuses[i]:
                    fills.append({"id": int(row_id), "fill_status": statuses[i],
                                  **dict(zip(OUTCOME_COLUMNS, merged[i]))})
        except Exception as exc:  # noqa: BLE001
            summary["errors"] += 1
            logger.error("advice fill failed for %s: %s", symbol, exc)
    summary["to_write"] = len(fills)
    if not dry_run:
        summary["updated"] = store.apply_fills(fills, filled_at=datetime.now(timezone.utc))
    return summary


def summary_line(summary: Dict[str, Any]) -> str:
    tag = "DRY RUN: " if summary.get("dry_run") else ""
    return tag + "advice " + " ".join(
        f"{k}={summary.get(k, 0)}" for k in ("pending_rows", "filled", "pending", "no_bars", "not_a_session", "updated",
                                             "errors", "topped_up", "top_up_failed", "top_up_waiting"))


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true", help="measure and count, write nothing (stored bars only)")
    ap.add_argument("--no-fetch", action="store_true", help="stored bars only: no bar top-up")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    summary = run(dry_run=args.dry_run, fetch=not args.no_fetch)
    print(json.dumps(summary, default=str, indent=2) if args.json else summary_line(summary))
    return 0


if __name__ == "__main__":
    sys.exit(main())
