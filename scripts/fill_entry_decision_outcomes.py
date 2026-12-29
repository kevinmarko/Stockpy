"""Fill the 5/10/20-session forward returns of logged entry decisions.

Reads ``EntryDecisionStore.pending_fills()`` and loads each symbol's adjusted
closes once (plus SPY) from ``HistoricalStore.read_stored_bars``.

Window alignment: horizons are counted in NYSE SESSIONS (weekdays minus
``holidays.NYSE``, from SPY's first stored bar to today), never in rows of the
symbol's own series and never in SPY's stored bars, so one missing SPY bar
neither shifts a horizon nor ends a row. Base = the decision's trading_date,
which must be a session; target of horizon h = the h-th session after it, and
it must be strictly before today's ET date. Without the calendar the job falls
back to SPY's stored bars as sessions (logged). The stock
(and SPY) return resolves only with a finite close on exactly the base date
and exactly the target date; a gap in the symbol's bars leaves the horizon
unresolved (None), never skipped over and never 0.

Attrition top-up: a skipped scan name rotates out of the universe and stops
getting stored bars, so without a top-up its outcome would go ``no_bars``
while taken names always resolve (survivorship in the skipped group). For
each pending symbol whose stored bars lack a needed base/target session, the
job tops up once per run via ``HistoricalStore().get_bars_bulk`` (the
FMP -> yfinance provider chain, which stores what it fetches; every request is
bounded by ``FMP_TIMEOUT_SECONDS`` / yfinance's request timeout, and one
symbol's failure never affects another). SPY is topped up too. ``--no-fetch``
keeps the stored-only behavior; ``--dry-run`` writes nothing anywhere (no
decision-store write, no bar-store write) and is always stored-only.

Status: ``filled`` (all horizons resolved), ``pending``, ``no_bars`` (final:
still unresolved more than 5 sessions past the 20-session horizon) or
``not_a_session`` (final: the decision date is a weekend or NYSE holiday inside
the calendar's range; a weekday session that only lacks a SPY bar stays pending). Stored horizon values are kept
(COALESCE). Idempotent. Exit 0 on success.

Afterwards it runs the advice scorecard's fill (``scripts/fill_advice_outcomes.py``).

Usage: python scripts/fill_entry_decision_outcomes.py [--dry-run] [--no-fetch] [--json]
"""
from __future__ import annotations

import argparse
import json
import logging
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Set, Tuple
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from execution.entry_decision_stats import (  # noqa: E402
    HORIZONS,
    NO_BARS_GRACE_SESSIONS,
    clean_closes,
    forward_window_returns,
    nyse_sessions,
    sessions_between,
    spy_sessions,
)

logger = logging.getLogger("fill_entry_decision_outcomes")
_ET = ZoneInfo("America/New_York")
SPY = "SPY"
FINAL_STATUSES = ("filled", "no_bars", "not_a_session")


def _today_et() -> pd.Timestamp:
    return pd.Timestamp(datetime.now(timezone.utc).astimezone(_ET).date())


def close_series(bars: Optional[pd.DataFrame]) -> Optional[pd.Series]:
    if bars is None or not isinstance(bars, pd.DataFrame) or bars.empty or "Close" not in bars.columns:
        return None
    return pd.to_numeric(bars["Close"], errors="coerce")


def _finite_or_none(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if np.isfinite(f) else None


def session_calendar(spy_close: Optional[pd.Series], today: Any) -> Tuple[pd.DatetimeIndex, bool]:
    """``(sessions, from_nyse_calendar)``: NYSE sessions over SPY's stored range
    (first to last bar, never past ``today``); SPY's own stored bars when the
    calendar is unavailable. Ending at SPY's last bar keeps a stale SPY series
    from aging rows into the final ``no_bars``."""
    spy_sess = spy_sessions(spy_close)
    if len(spy_sess) == 0:
        return spy_sess, False
    cal = nyse_sessions(spy_sess.min(), min(spy_sess.max(), pd.Timestamp(today).normalize()))
    if cal is None:
        logger.warning("NYSE calendar unavailable; counting sessions in SPY's stored bars.")
        return spy_sess, False
    return cal, True


def compute_fill(
    decision_date: Any,
    sym_close: Optional[pd.Series],
    spy_close: Optional[pd.Series],
    today: Any,
    horizons=HORIZONS,
    existing: Optional[Dict[str, Any]] = None,
    calendar: Optional[Tuple[pd.DatetimeIndex, bool]] = None,
) -> Dict[str, Any]:
    """``{"fwd": {h: float|None}, "spy": {h: float|None}, "status": str}``.

    ``existing`` (a pending row's stored ``fwd_ret_*``/``spy_ret_*``) is
    coalesced in first, so a value measured on an earlier run counts toward
    the status and is never replaced.
    """
    day = pd.Timestamp(decision_date).normalize()
    today_ts = pd.Timestamp(today).normalize()
    sess, from_cal = calendar if calendar is not None else session_calendar(spy_close, today_ts)
    f = forward_window_returns(sym_close, day, horizons, today=today_ts, sessions=sess)
    s = forward_window_returns(spy_close, day, horizons, today=today_ts, sessions=sess)
    existing = existing or {}
    fwd = {h: _finite_or_none(existing.get(f"fwd_ret_{h}d")) for h in horizons}
    spy = {h: _finite_or_none(existing.get(f"spy_ret_{h}d")) for h in horizons}
    for h in horizons:
        fwd[h] = fwd[h] if fwd[h] is not None else f[h]["ret"]
        spy[h] = spy[h] if spy[h] is not None else s[h]["ret"]
    if all(fwd[h] is not None and spy[h] is not None for h in horizons):
        status = "filled"
    elif (
        len(sess) and day not in sess and sess.min() < day < sess.max()
        # Without the calendar a missing SPY bar is not proof of a closed
        # market: only a weekend is final then.
        and (from_cal or day.dayofweek >= 5)
    ):
        status = "not_a_session"
    else:
        elapsed = sessions_between(sess, day, today_ts) if len(sess) else None
        if elapsed is not None and len(sess) and sess.min() <= day and elapsed > max(horizons) + NO_BARS_GRACE_SESSIONS:
            status = "no_bars"
        else:
            status = "pending"
    return {"fwd": fwd, "spy": spy, "status": status}


def needed_sessions(decision_dates: Iterable[Any], spy_close: Optional[pd.Series], today: Any,
                    horizons=HORIZONS) -> Set[pd.Timestamp]:
    """Base and already-due target sessions a symbol needs closes on."""
    today_ts = pd.Timestamp(today).normalize()
    sess, _ = session_calendar(spy_close, today_ts)
    need: Set[pd.Timestamp] = set()
    for d in decision_dates:
        day = pd.Timestamp(d).normalize()
        if day not in sess:
            continue
        pos = int(sess.get_loc(day))
        need.add(day)
        for h in horizons:
            if pos + h < len(sess) and sess[pos + h] < today_ts:
                need.add(sess[pos + h])
    return need


def _covers(closes: Optional[pd.Series], need: Set[pd.Timestamp]) -> bool:
    if not need:
        return True
    have = set(clean_closes(closes).index)
    return need.issubset(have)


def run(*, dry_run: bool = False, fetch: bool = True, store=None, hist=None, fetch_hist=None,
        today: Any = None) -> Dict[str, Any]:
    """One fill pass. ``fetch`` tops up missing bars via ``fetch_hist``
    (default a write-mode ``HistoricalStore``); ``dry_run`` forces stored-only."""
    from data.entry_decision_store import EntryDecisionStore

    fetch = bool(fetch) and not dry_run
    today_ts = pd.Timestamp(today).normalize() if today is not None else _today_et()
    store = store or EntryDecisionStore(readonly=dry_run)
    pend = store.pending_fills()
    summary: Dict[str, Any] = {
        "dry_run": dry_run, "fetch": fetch, "today_et": str(today_ts.date()), "pending_rows": int(len(pend)),
        "updated": 0, "filled": 0, "still_pending": 0, "no_bars": 0, "not_a_session": 0, "errors": 0,
        "topped_up": [], "top_up_failed": [], "rows": [],
    }
    if pend.empty:
        return summary
    if hist is None:
        from data.historical_store import HistoricalStore

        hist = HistoricalStore(readonly=True)
    min_date = pd.to_datetime(pend["trading_date"], errors="coerce").min()
    lookback = int((today_ts - min_date).days + 90) if pd.notna(min_date) else 365
    cache: Dict[str, Optional[pd.Series]] = {}

    def _stored(sym: str) -> Optional[pd.Series]:
        if sym not in cache:
            try:
                cache[sym] = close_series(hist.read_stored_bars(sym, lookback))
            except Exception as exc:  # noqa: BLE001 - one bad symbol never aborts the run
                logger.warning("closes for %s unavailable: %s", sym, exc)
                cache[sym] = None
        return cache[sym]

    def _top_up(symbols) -> None:
        nonlocal fetch_hist
        symbols = sorted(set(symbols))
        if not symbols:
            return
        try:
            if fetch_hist is None:
                from data.historical_store import HistoricalStore

                fetch_hist = HistoricalStore()
            got = fetch_hist.get_bars_bulk(symbols, lookback) or {}
        except Exception as exc:  # noqa: BLE001 - best-effort; stored bars still used
            logger.warning("bar top-up failed for %s: %s", symbols, exc)
            summary["top_up_failed"].extend(symbols)
            return
        for sym in symbols:
            try:
                c = close_series(got.get(sym))
                if c is not None and len(clean_closes(c)):
                    base = cache.get(sym)
                    merged = c if base is None else pd.concat([clean_closes(base), clean_closes(c)])
                    cache[sym] = clean_closes(merged)
                    summary["topped_up"].append(sym)
                else:
                    summary["top_up_failed"].append(sym)
            except Exception as exc:  # noqa: BLE001
                logger.warning("bar top-up for %s unusable: %s", sym, exc)
                summary["top_up_failed"].append(sym)

    syms = pend["symbol"].astype(str).str.upper()
    _stored(SPY)
    if fetch:
        _top_up([SPY])
    spy_close = cache.get(SPY)
    calendar = session_calendar(spy_close, today_ts)

    if fetch:
        need_fetch = []
        for sym, grp in pend.groupby(syms):
            try:
                if sym == SPY:
                    continue
                need = needed_sessions(grp["trading_date"], spy_close, today_ts)
                if not _covers(_stored(sym), need):
                    need_fetch.append(sym)
            except Exception as exc:  # noqa: BLE001
                logger.warning("coverage check for %s failed: %s", sym, exc)
        _top_up(need_fetch)

    now = datetime.now(timezone.utc)
    for sym, grp in pend.groupby(syms):
        try:
            sc = spy_close if sym == SPY else _stored(sym)
            for _, r in grp.iterrows():
                res = compute_fill(r["trading_date"], sc, spy_close, today_ts, existing=r.to_dict(),
                                   calendar=calendar)
                summary["rows"].append({"id": int(r["id"]), "symbol": sym, "trading_date": r["trading_date"],
                                        "status": res["status"], "fwd": res["fwd"], "spy": res["spy"]})
                key = res["status"] if res["status"] in FINAL_STATUSES else "still_pending"
                summary[key] += 1
                if not dry_run:
                    store.update_fill(int(r["id"]), fwd=res["fwd"], spy=res["spy"],
                                      fill_status=res["status"], filled_at=now)
                    summary["updated"] += 1
        except Exception as exc:  # noqa: BLE001
            summary["errors"] += 1
            logger.error("fill failed for %s: %s", sym, exc)
    return summary


def _fill_advice(*, dry_run: bool, fetch: bool) -> Dict[str, Any]:
    """The advice scorecard's daily fill (``scripts/fill_advice_outcomes.py``), run
    here so the schedule already installed for this script covers it. Its failure
    never fails this job."""
    try:
        from scripts.fill_advice_outcomes import run as run_advice, summary_line

        advice = run_advice(dry_run=dry_run, fetch=fetch)
        return {**advice, "line": summary_line(advice)}
    except Exception as exc:  # noqa: BLE001
        logger.error("advice outcome fill failed: %s", exc)
        return {"error": str(exc)}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("--dry-run", action="store_true",
                    help="print what would be written; write nothing anywhere (implies stored bars only)")
    ap.add_argument("--no-fetch", action="store_true", help="stored bars only: no bar top-up")
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args(argv)
    summary = run(dry_run=args.dry_run, fetch=not args.no_fetch)
    advice = _fill_advice(dry_run=args.dry_run, fetch=not args.no_fetch)
    summary["advice"] = advice
    if args.json:
        print(json.dumps(summary, default=str, indent=2))
    else:
        tag = "DRY RUN: " if args.dry_run else ""
        print(f"{tag}pending={summary['pending_rows']} filled={summary['filled']} "
              f"still_pending={summary['still_pending']} no_bars={summary['no_bars']} "
              f"not_a_session={summary['not_a_session']} updated={summary['updated']} errors={summary['errors']} "
              f"topped_up={len(summary['topped_up'])} top_up_failed={len(summary['top_up_failed'])}")
        print(advice.get("line") or f"advice outcomes not filled: {advice.get('error')}")
        if args.dry_run:
            for r in summary["rows"]:
                print(f"  id={r['id']} {r['symbol']} {r['trading_date']} -> {r['status']} fwd={r['fwd']} spy={r['spy']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
