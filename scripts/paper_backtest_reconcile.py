"""Reconcile the live main_pipeline paper trades with the paper-rules backtest (read-only).

Lines up every ``main_pipeline`` paper trade (``paper_closed_trades`` + open
``paper_positions``, entry-time ATR from ``paper_entry_snapshots``) whose ET
entry date is inside ``--start``..``--end`` against the trades the validated
paper-rules replay (``validation/paper_rules_replay.py::simulate_paper_rules``)
made on the same symbols and dates, and classifies each gap.

Where the backtest trades come from
-----------------------------------
The replay engine is NOT re-implemented here. It cannot run offline from the
stored data either: its score panel
(``scripts/refresh_validations.py::_compute_signal_replay_panel``) downloads
OHLCV for the whole capped universe (``_download_ohlcv``) and needs the PIT HMM
series, and ``refresh_validations`` does not persist the per-trade list
(``SimResult.trades``) -- only aggregate diagnostics. So the backtest side is
read from ``--backtest-trades FILE``: a JSON list (or ``{"trades": [...]}``) in
``SimResult.trades``' own shape (``symbol``, ``entry_date``, ``entry_price``,
``exit_date``, ``exit_price``, ``reason``, optional ``pnl`` / ``shares``), e.g.
dumped from a ``_paper_rules_family(closes)["sims"]["V3X"].trades`` run. Without
it every backtest field is ``null`` and only the live-only diagnostics run
(``stop_not_applied``, MAE, SPY return, exit-rule history); the report says so.

Per live trade: entry/exit dates and prices, gross and net return, SPY return
over the same span, holding days, exit reason, the matched backtest trade
(same symbol, entry within ``--match-sessions`` sessions, one-to-one, nearest
first) and the gap classes:

* ``missing_in_backtest`` -- backtest supplied, no backtest trade matches;
* ``missing_in_live`` -- a backtest trade (entry in the window) with no live match;
* ``exit_timing_later`` / ``exit_timing_earlier`` -- live exit more than
  ``--match-sessions`` sessions after / before the backtest exit (an open live
  position whose backtest twin exited counts as later);
* ``entry_price_gap`` -- |live entry / backtest entry - 1| > ``--entry-gap``;
* ``stop_not_applied`` -- not closed by ``stop_atr`` although the stop the rules
  set at entry (``entry - m x ATR``) was breached by a daily close inside the
  holding window (checked with the live rule,
  ``execution.paper_entry_rules.evaluate_atr_stop``, incl. its 0.5-2.0
  price-ratio guard). The ATR is the RECORDED entry ATR when
  ``paper_entry_snapshots`` has one (the live rule's preference), else the
  replay's own ATR14 (``paper_rules_replay.compute_atr``) on stored
  ``price_bars`` dated STRICTLY BEFORE the ET entry date; both are shown. A
  trade closed by a signal exit (any reason but ``stop_atr``) is not charged
  for a breach visible only in the exit session or exit price, because
  ``evaluate_atr_stops`` skips symbols already closing on a signal. Shorts get
  no stop (the live stop is long-only; reason given). ``stop_rule_live`` is
  true when the breach came on/after the first live ``stop_atr`` exit; earlier
  it is null = "unknown whether the stop was active" (a missing exit proves
  nothing; only code/settings history could).

Summary: win rate, average win, average loss, payoff ratio and the break-even
win rate ``1 / (1 + payoff)`` for live and backtest (gross and net bases);
counts per gap class; the first exit date of every ``close_reason`` over the
whole main_pipeline history; and the max adverse excursion before exit (post-fill: entry-session close,
then later sessions' lows -- highs for shorts; a whole-day-low version that includes
the pre-fill entry-day low is a second field) for live losers, NaN
(``null``) when bars are missing.

Disclosed limits: stored bars are dividend-adjusted while live fills are raw
quotes (small level offset, larger the further back); daily bars only (the live
stop runs on intraday dashboard prices, so a breach seen only intraday is
invisible here, and the entry-day low may predate the fill). No S1/S2/S3 arm,
shadow leg or sleeve is read: main_pipeline only.

Usage: python scripts/paper_backtest_reconcile.py [--start YYYY-MM-DD] [--end YYYY-MM-DD]
           [--backtest-trades FILE] [--match-sessions 3] [--entry-gap 0.01]
           [--atr-multiple 2.5] [--json]
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Any, Dict, List, Mapping, Optional, Sequence
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from scripts._bootstrap import bootstrap  # noqa: E402

bootstrap()

import numpy as np  # noqa: E402
import pandas as pd  # noqa: E402

from execution.paper_entry_rules import (  # noqa: E402
    ENTRY_ATR_KEY,
    evaluate_atr_stop,
)
from scripts.feature_freeze_status import (  # noqa: E402
    PIPELINE_STRATEGY_ID,
    _has_table,
    _parse_ts,
    pipeline_owned,
)
from validation.paper_rules_replay import ATR_LENGTH, ATR_STOP_MULTIPLE, compute_atr  # noqa: E402

logger = logging.getLogger(__name__)

_ET = ZoneInfo("America/New_York")
DEFAULT_MATCH_SESSIONS = 3
DEFAULT_ENTRY_GAP = 0.01
# Calendar days of bars read before the earliest entry: ATR14 (Wilder/RMA) needs
# a warm-up, and ~170 sessions leaves the seed's weight below 1e-5.
_BARS_LOOKBACK_DAYS = 250
STOP_ATR_REASON = "stop_atr"

GAP_CLASSES = ("missing_in_backtest", "missing_in_live", "exit_timing_later",
               "exit_timing_earlier", "stop_not_applied", "entry_price_gap")

BACKTEST_UNAVAILABLE = (
    "backtest trades not supplied (--backtest-trades): the paper-rules replay cannot run offline from "
    "stored data (its score panel downloads OHLCV for the capped universe) and refresh_validations "
    "does not persist SimResult.trades; backtest fields are null and missing_in_* / exit_timing / "
    "entry_price_gap are not computed")
CAVEATS = (
    "Stored price_bars are dividend-adjusted; live fills are raw quotes (small level offset).",
    "Daily bars only: an intraday-only stop breach is invisible; the entry-day low may predate the fill.",
    "main_pipeline only; operator-excluded trades (EXCLUDED_TRADES) are left out; no S1/S2/S3 arm, "
    "shadow leg or sleeve is read.",
)


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def _finite(v: Any) -> Optional[float]:
    try:
        f = float(v)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _et_date(ts: Any) -> Optional[date]:
    if isinstance(ts, date) and not isinstance(ts, datetime):
        return ts
    dt = _parse_ts(ts)
    return None if dt is None else dt.astimezone(_ET).date()


def _to_date(v: Any) -> Optional[date]:
    """A backtest date (Timestamp / ISO date / ISO datetime) as a plain date."""
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.date()
    if isinstance(v, date):
        return v
    try:
        return pd.Timestamp(str(v)).date()
    except (ValueError, TypeError):
        return None


def _ret(entry: Any, exit_: Any, side: str = "LONG") -> Optional[float]:
    e, x = _finite(entry), _finite(exit_)
    if e is None or x is None or e < 1e-12:
        return None
    r = x / e - 1.0
    return -r if side in ("SHORT",) else r


def _nan_to_none(v: Any) -> Any:
    if isinstance(v, float) and not math.isfinite(v):
        return None
    return v


# --------------------------------------------------------------------------
# bar math (pure, lookahead-safe)
# --------------------------------------------------------------------------

def bars_before(bars: Optional[pd.DataFrame], day: date) -> pd.DataFrame:
    """Bars dated strictly before ``day`` (the stop level may use nothing later)."""
    if bars is None or bars.empty:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close"])
    return bars[bars.index < pd.Timestamp(day)]


def entry_atr_from_bars(bars: Optional[pd.DataFrame], entry_day: date,
                        length: int = ATR_LENGTH) -> Optional[float]:
    """ATR(length) at the last session before ``entry_day``, from bars dated
    strictly before it (the replay's ``compute_atr``). None when unmeasurable."""
    pre = bars_before(bars, entry_day)
    if len(pre) < length + 1:
        return None
    try:
        atr = compute_atr({"X": pre}, pd.DatetimeIndex(pre.index), ["X"], length=length)["X"]
    except Exception as exc:  # noqa: BLE001 -- an unmeasurable ATR is None, never a guess
        logger.debug("ATR failed: %s", exc)
        return None
    v = _finite(atr.iloc[-1]) if len(atr) else None
    return v if v is not None and v > 0 else None


def window_bars(bars: Optional[pd.DataFrame], start: date, end: date) -> pd.DataFrame:
    if bars is None or bars.empty:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close"])
    return bars[(bars.index >= pd.Timestamp(start)) & (bars.index <= pd.Timestamp(end))]


def stop_breach(bars: Optional[pd.DataFrame], entry_day: date, last_day: date, entry_price: Any,
                exit_price: Any, atr: Optional[float], multiple: float, *,
                atr_recorded: Optional[float] = None, close_reason: Optional[str] = None,
                side: str = "LONG") -> Dict[str, Any]:
    """Was the rules' stop (``entry - multiple x atr``) breached before exit?

    The ATR is the RECORDED entry ATR when present (the live rule,
    ``evaluate_atr_stop``, prefers it) else ``atr`` (pre-entry bars only);
    both are returned (``atr_recorded`` / ``atr_bars``) with the one used
    (``atr_used`` / ``atr_source``). Checks every daily close from the entry date
    through ``last_day`` and the exit price with ``evaluate_atr_stop`` (incl. its
    price-ratio guard).

    Signal-exit precedence: ``evaluate_atr_stops`` skips a symbol that is already
    closing on a signal exit, so for a closed trade whose reason is neither
    ``stop_atr`` nor unknown the stop could only have fired on a close BEFORE the
    exit session; the exit-session close and the exit price are not counted
    (``exit_only_breach_ignored`` says when one would have been).
    The live stop is long-only: a short has no evaluated stop (reason given)."""
    entry = _finite(entry_price)
    rec = _finite(atr_recorded)
    rec = rec if rec is not None and rec > 0 else None
    bar_atr = _finite(atr)
    used, source = (rec, "recorded") if rec is not None else (bar_atr, "bars" if bar_atr is not None else None)
    out: Dict[str, Any] = {"stop_level": None, "breached": None, "first_breach_date": None,
                           "breach_source": None, "reason": None, "atr_used": used, "atr_source": source,
                           "atr_recorded": rec, "atr_bars": bar_atr, "exit_only_breach_ignored": False}
    if not (multiple > 0):
        out["reason"] = "stop_multiple_off"
        return out
    if side == "SHORT":
        out["reason"] = "short_position_not_evaluated (the live ATR stop is long-only)"
        return out
    if entry is None or used is None:
        out["reason"] = "entry_price_unavailable" if entry is None else "atr_unavailable"
        return out
    out["stop_level"] = entry - float(multiple) * used
    exited = exit_price is not None
    reason = str(close_reason or "").strip().lower()
    signal_exit = exited and reason not in ("", STOP_ATR_REASON, "unavailable")
    window_end = (last_day - timedelta(days=1)) if signal_exit else last_day
    for d, c in window_bars(bars, entry_day, window_end)["Close"].items():
        dec, _ = evaluate_atr_stop(symbol="X", entry_price=entry, price=c, entry_atr=used,
                                   current_atr=None, multiple=multiple)
        if dec is not None:
            out.update(breached=True, first_breach_date=pd.Timestamp(d).date().isoformat(),
                       breach_source="daily_close")
            return out
    if exited:
        dec, _ = evaluate_atr_stop(symbol="X", entry_price=entry, price=exit_price, entry_atr=used,
                                   current_atr=None, multiple=multiple)
        if dec is not None:
            if signal_exit:
                out["exit_only_breach_ignored"] = True
            else:
                out.update(breached=True, first_breach_date=last_day.isoformat(), breach_source="exit_price")
                return out
    out["breached"] = False
    return out


def max_adverse_excursion(bars: Optional[pd.DataFrame], entry_day: date, exit_day: date,
                          entry_price: Any, *, whole_day: bool = False, side: str = "LONG") -> float:
    """Worst price vs entry from the entry date through the exit date, as a
    return (<= 0 when the price ever moved against the position). NaN when no
    bar covers the window or the entry price is unusable.

    Default (post-fill): the entry session contributes only its CLOSE (the fill
    came during the session, so its low may predate it); later sessions
    contribute their lows (highs for a short; close where missing).
    ``whole_day=True`` uses the entry session's full low/high too (biased
    adverse by pre-fill movement)."""
    entry = _finite(entry_price)
    w = window_bars(bars, entry_day, exit_day)
    if entry is None or entry < 1e-12 or w.empty:
        return float("nan")
    short = side == "SHORT"
    col = "High" if short else "Low"
    ext = pd.to_numeric(w[col], errors="coerce") if col in w else pd.Series(np.nan, index=w.index)
    closes = pd.to_numeric(w["Close"], errors="coerce")
    px = ext.where(np.isfinite(ext), closes)
    if not whole_day:
        first = pd.Timestamp(entry_day)
        on_entry = w.index.normalize() == first
        px = px.where(~on_entry, closes)
    px = px[np.isfinite(px) & (px > 0)]
    if px.empty:
        return float("nan")
    if short:
        return float(min(-(px.max() / entry - 1.0), 0.0))
    return float(min(px.min() / entry - 1.0, 0.0))


def spy_return(spy: Optional[pd.DataFrame], entry_day: date, exit_day: date) -> Optional[float]:
    """SPY close on the last session before the entry date -> SPY close on the
    last session at or before the exit date. None when either is missing."""
    if spy is None or spy.empty:
        return None
    pre = spy[spy.index < pd.Timestamp(entry_day)]["Close"].dropna()
    post = spy[spy.index <= pd.Timestamp(exit_day)]["Close"].dropna()
    if pre.empty or post.empty or post.index[-1] < pd.Timestamp(entry_day):
        return None
    return _ret(pre.iloc[-1], post.iloc[-1])


def session_distance(a: date, b: date, calendar: Optional[Sequence[date]]) -> int:
    """Signed sessions from ``a`` to ``b`` (positive when ``b`` is later): the
    stored SPY session calendar, or weekdays when it does not cover both."""
    if a == b:
        return 0
    lo, hi = (a, b) if a < b else (b, a)
    if calendar and min(calendar) <= lo and max(calendar) >= hi:
        n = sum(1 for d in calendar if lo < d <= hi)
    else:
        n = int(np.busday_count(lo, hi))
    return n if b > a else -n


# --------------------------------------------------------------------------
# matching, classification, stats (pure)
# --------------------------------------------------------------------------

def match_trades(live: List[Dict[str, Any]], bt: List[Dict[str, Any]], *,
                 max_sessions: int, calendar: Optional[Sequence[date]]) -> Dict[int, int]:
    """One-to-one live index -> backtest index: same symbol, |entry distance|
    <= ``max_sessions``, nearest pairs first (ties: earlier live, then earlier bt)."""
    pairs = []
    for i, lt in enumerate(live):
        for j, b in enumerate(bt):
            if lt["symbol"] != b["symbol"] or lt["entry_day"] is None or b["entry_day"] is None:
                continue
            d = abs(session_distance(lt["entry_day"], b["entry_day"], calendar))
            if d <= max_sessions:
                pairs.append((d, i, j))
    out: Dict[int, int] = {}
    used: set = set()
    for _d, i, j in sorted(pairs):
        if i in out or j in used:
            continue
        out[i] = j
        used.add(j)
    return out


def return_stats(returns: Sequence[Optional[float]]) -> Dict[str, Any]:
    """Win rate, average win/loss, payoff = avg win / |avg loss| and the
    break-even win rate (1 - p0) / (1 + payoff), p0 the share of exactly-zero
    returns (a flat trade neither wins nor loses). None (never 0) when unmeasurable."""
    r = [x for x in (_finite(v) for v in returns) if x is not None]
    wins = [x for x in r if x > 0]
    losses = [x for x in r if x < 0]
    avg_win = float(np.mean(wins)) if wins else None
    avg_loss = float(np.mean(losses)) if losses else None
    payoff = (avg_win / abs(avg_loss)) if (avg_win is not None and avg_loss is not None
                                           and abs(avg_loss) >= 1e-12) else None
    p0 = (len(r) - len(wins) - len(losses)) / len(r) if r else None
    be = (1.0 - p0) / (1.0 + payoff) if (payoff is not None and p0 is not None) else None
    win_rate = len(wins) / len(r) if r else None
    return {"n": len(r), "wins": len(wins), "losses": len(losses), "win_rate": win_rate,
            "avg_win": avg_win, "avg_loss": avg_loss, "payoff_ratio": payoff,
            "breakeven_win_rate": be, "zero_return_share": p0,
            "win_rate_minus_breakeven": (win_rate - be) if (win_rate is not None and be is not None) else None,
            "mean_return": float(np.mean(r)) if r else None}


def exit_rule_first_fired(all_closed: List[Dict[str, Any]]) -> Dict[str, Dict[str, Any]]:
    """First (and last) ET exit date and count per ``close_reason``, whole history."""
    out: Dict[str, Dict[str, Any]] = {}
    for t in all_closed:
        reason = str(t.get("close_reason") or "").strip() or "unavailable"
        d = _et_date(t.get("exit_ts"))
        row = out.setdefault(reason, {"first_exit": None, "last_exit": None, "count": 0})
        row["count"] += 1
        if d is not None:
            iso = d.isoformat()
            row["first_exit"] = iso if row["first_exit"] is None or iso < row["first_exit"] else row["first_exit"]
            row["last_exit"] = iso if row["last_exit"] is None or iso > row["last_exit"] else row["last_exit"]
    return dict(sorted(out.items(), key=lambda kv: (kv[1]["first_exit"] or "9999", kv[0])))


def normalize_backtest_trades(raw: Any) -> List[Dict[str, Any]]:
    """``SimResult.trades``-shaped dicts -> rows with plain dates and returns."""
    items = raw.get("trades", []) if isinstance(raw, Mapping) else (raw or [])
    out = []
    for t in items:
        if not isinstance(t, Mapping):
            continue
        sym = str(t.get("symbol") or "").upper()
        if not sym:
            continue
        entry, exit_ = _finite(t.get("entry_price")), _finite(t.get("exit_price"))
        shares, pnl = _finite(t.get("shares")), _finite(t.get("pnl"))
        net = (pnl / (shares * entry) if (pnl is not None and shares is not None and entry is not None
                                          and shares * entry >= 1e-12) else None)
        out.append({"symbol": sym, "entry_day": _to_date(t.get("entry_date")), "entry_price": entry,
                    "exit_day": _to_date(t.get("exit_date")), "exit_price": exit_,
                    "reason": t.get("reason"), "return_gross": _ret(entry, exit_), "return_net": net})
    return out


def _live_row(t: Mapping[str, Any], *, is_open: bool) -> Dict[str, Any]:
    # paper_closed_trades.side is the POSITION side ("buy" = long,
    # PaperAccountStore._record_closed_trade); an open row's sign is its qty.
    if is_open:
        q = _finite(t.get("qty"))
        pos_side = "SHORT" if q is not None and q < 0 else "LONG"
    else:
        pos_side = "SHORT" if str(t.get("side") or "").upper() == "SELL" else "LONG"
    entry_price = _finite(t.get("entry_price") if not is_open else t.get("avg_entry_price"))
    exit_price = None if is_open else _finite(t.get("exit_price"))
    return {"trade_id": t.get("trade_id"), "symbol": str(t.get("symbol") or "").upper(),
            "status": "open" if is_open else "closed", "side": pos_side,
            "entry_day": _et_date(t.get("entry_ts")), "entry_price": entry_price,
            "exit_day": None if is_open else _et_date(t.get("exit_ts")), "exit_price": exit_price,
            "close_reason": None if is_open else (str(t.get("close_reason") or "").strip() or "unavailable"),
            "return_gross": _ret(entry_price, exit_price, pos_side) if not is_open else None,
            "return_net": None if is_open else _finite(t.get("realized_pnl_pct")),
            "holding_days_db": None if is_open else _finite(t.get("holding_period_days")),
            "entry_atr_recorded": _finite(t.get("entry_atr_recorded"))}


def build_report(*, closed: List[Dict[str, Any]], open_rows: List[Dict[str, Any]],
                 all_pipeline_closed: List[Dict[str, Any]],
                 bars_by_symbol: Mapping[str, pd.DataFrame], backtest: Optional[List[Dict[str, Any]]],
                 start: date, end: date, match_sessions: int = DEFAULT_MATCH_SESSIONS,
                 entry_gap: float = DEFAULT_ENTRY_GAP, atr_multiple: float = ATR_STOP_MULTIPLE,
                 excluded_count: int = 0) -> Dict[str, Any]:
    """Pure reconciliation. ``closed`` / ``open_rows`` are main_pipeline rows
    (closed rows as ``get_full_closed_trades`` returns them, open rows as
    ``_read_open_pipeline_rows`` does, each optionally with
    ``entry_atr_recorded``); ``backtest`` is None when not supplied."""
    live = [_live_row(t, is_open=False) for t in closed] + [_live_row(t, is_open=True) for t in open_rows]
    live = [r for r in live if r["entry_day"] is not None and start <= r["entry_day"] <= end]
    live.sort(key=lambda r: (r["entry_day"], r["symbol"], str(r["trade_id"])))
    spy = bars_by_symbol.get("SPY")
    calendar = sorted(pd.Timestamp(d).date() for d in spy.index) if spy is not None and len(spy) else None
    reason_history = exit_rule_first_fired(all_pipeline_closed)
    stop_live_since = (reason_history.get(STOP_ATR_REASON) or {}).get("first_exit")

    bt = None if backtest is None else [
        b for b in backtest if b["entry_day"] is not None and start <= b["entry_day"] <= end]
    matches = match_trades(live, bt, max_sessions=match_sessions, calendar=calendar) if bt is not None else {}
    gap_counts = {g: 0 for g in GAP_CLASSES}

    rows = []
    for i, r in enumerate(live):
        bars = bars_by_symbol.get(r["symbol"])
        last_day = r["exit_day"] or end
        atr = entry_atr_from_bars(bars, r["entry_day"])
        stop = stop_breach(bars, r["entry_day"], last_day, r["entry_price"], r["exit_price"], atr, atr_multiple,
                           atr_recorded=r["entry_atr_recorded"], close_reason=r["close_reason"],
                           side=r["side"])
        gaps: List[str] = []
        if stop["breached"] and r["close_reason"] != STOP_ATR_REASON:
            gaps.append("stop_not_applied")
        # True: breach on/after the first live stop_atr exit (the rule demonstrably ran). None: no
        # breach, or the breach predates the first stop_atr exit -> unknown whether the stop was
        # active (no exit proves nothing either way; only code/settings history could).
        stop["stop_rule_live"] = (True if stop["breached"] and stop_live_since is not None
                                  and stop["first_breach_date"] >= stop_live_since else None)
        hold = (session_distance(r["entry_day"], r["exit_day"], calendar) if r["exit_day"] else None)
        is_loser = bool(r["exit_day"] and r["return_gross"] is not None and r["return_gross"] < 0)
        mae = (max_adverse_excursion(bars, r["entry_day"], r["exit_day"], r["entry_price"], side=r["side"])
               if is_loser else None)
        mae_whole = (max_adverse_excursion(bars, r["entry_day"], r["exit_day"], r["entry_price"],
                                           whole_day=True, side=r["side"]) if is_loser else None)
        match = None
        if bt is not None:
            j = matches.get(i)
            if j is None:
                gaps.append("missing_in_backtest")
            else:
                b = bt[j]
                match = {k: (v.isoformat() if isinstance(v, date) else v) for k, v in b.items()}
                match["entry_session_offset"] = session_distance(b["entry_day"], r["entry_day"], calendar)
                if b["exit_day"] is not None:
                    if r["exit_day"] is None:
                        if session_distance(b["exit_day"], end, calendar) > match_sessions:
                            gaps.append("exit_timing_later")
                    else:
                        off = session_distance(b["exit_day"], r["exit_day"], calendar)
                        match["exit_session_offset"] = off
                        if off > match_sessions:
                            gaps.append("exit_timing_later")
                        elif off < -match_sessions:
                            gaps.append("exit_timing_earlier")
                if (r["entry_price"] is not None and b["entry_price"] is not None
                        and b["entry_price"] >= 1e-12
                        and abs(r["entry_price"] / b["entry_price"] - 1.0) > entry_gap):
                    gaps.append("entry_price_gap")
        for g in gaps:
            gap_counts[g] += 1
        rows.append({
            "trade_id": r["trade_id"], "symbol": r["symbol"], "status": r["status"],
            "entry_date": r["entry_day"].isoformat(), "entry_price": r["entry_price"],
            "exit_date": r["exit_day"].isoformat() if r["exit_day"] else None, "exit_price": r["exit_price"],
            "return_gross": r["return_gross"], "return_net": r["return_net"],
            "spy_return": spy_return(spy, r["entry_day"], last_day),
            "holding_sessions": hold, "holding_days_db": r["holding_days_db"],
            "exit_reason": r["close_reason"],
            "entry_atr_bars": atr, "entry_atr_recorded": r["entry_atr_recorded"], "stop": stop,
            "mae_before_exit": _nan_to_none(mae) if mae is not None else None,
            "mae_measured": (None if mae is None else bool(math.isfinite(mae))),
            "mae_whole_day_low": _nan_to_none(mae_whole) if mae_whole is not None else None,
            "side": r["side"],
            "backtest_match": match, "gaps": gaps,
        })

    missing_in_live = []
    if bt is not None:
        matched = set(matches.values())
        for j, b in enumerate(bt):
            if j not in matched:
                missing_in_live.append({k: (v.isoformat() if isinstance(v, date) else v) for k, v in b.items()})
        gap_counts["missing_in_live"] = len(missing_in_live)

    closed_rows = [x for x in rows if x["status"] == "closed"]
    losers = [x for x in closed_rows if x["return_gross"] is not None and x["return_gross"] < 0]
    maes = [x["mae_before_exit"] for x in losers if x["mae_before_exit"] is not None]
    maes_whole = [x["mae_whole_day_low"] for x in losers if x["mae_whole_day_low"] is not None]
    return {
        "window": {"start": start.isoformat(), "end": end.isoformat()},
        "params": {"match_sessions": match_sessions, "entry_gap": entry_gap, "atr_multiple": atr_multiple,
                   "atr_length": ATR_LENGTH},
        "strategy_id": PIPELINE_STRATEGY_ID,
        "backtest_supplied": backtest is not None,
        "backtest_note": None if backtest is not None else BACKTEST_UNAVAILABLE,
        "excluded_pipeline_trades": excluded_count,
        "trades": rows,
        "missing_in_live": missing_in_live,
        "summary": {
            "live": {"closed": len(closed_rows), "open": len(rows) - len(closed_rows),
                     "gross": return_stats([x["return_gross"] for x in closed_rows]),
                     "net": return_stats([x["return_net"] for x in closed_rows])},
            "backtest": (None if bt is None else
                         {"trades": len(bt),
                          "gross": return_stats([b["return_gross"] for b in bt]),
                          "net": return_stats([b["return_net"] for b in bt])}),
            "gap_counts": gap_counts if bt is not None else {
                g: (gap_counts[g] if g == "stop_not_applied" else None) for g in GAP_CLASSES},
            "exit_rule_history": reason_history,
            "stop_atr_first_fired": stop_live_since,
            "live_losers_mae": {"losers": len(losers), "measured": len(maes),
                                "unmeasured": len(losers) - len(maes),
                                "mean": float(np.mean(maes)) if maes else None,
                                "worst": float(min(maes)) if maes else None,
                                "basis": "post-fill: entry-session close, then later sessions' lows (highs for shorts)",
                                "whole_day_low_mean": float(np.mean(maes_whole)) if maes_whole else None,
                                "whole_day_low_worst": float(min(maes_whole)) if maes_whole else None},
        },
        "caveats": list(CAVEATS),
    }


# --------------------------------------------------------------------------
# read-only DB access
# --------------------------------------------------------------------------

def read_bars(engine: Any, symbols: Sequence[str], since: date) -> Dict[str, pd.DataFrame]:
    """Stored daily bars (``price_bars``) per symbol from ``since`` on."""
    if not symbols or not _has_table(engine, "price_bars"):
        return {}
    from sqlalchemy import text
    out: Dict[str, pd.DataFrame] = {}
    with engine.connect() as conn:
        for sym in sorted(set(symbols)):
            try:
                rows = conn.execute(text(
                    "SELECT date, open, high, low, close FROM price_bars WHERE symbol = :s AND date >= :d "
                    "ORDER BY date"), {"s": sym, "d": since.isoformat()}).fetchall()
            except Exception as exc:  # noqa: BLE001 -- one bad symbol never aborts the report
                logger.debug("bars read failed for %s: %s", sym, exc)
                continue
            if not rows:
                continue
            df = pd.DataFrame(rows, columns=["date", "Open", "High", "Low", "Close"])
            df.index = pd.to_datetime(df.pop("date").astype(str).str[:10])
            df = df.apply(pd.to_numeric, errors="coerce")
            out[sym] = df[~df.index.duplicated(keep="last")].sort_index()
    return out


def read_recorded_entry_atr(engine: Any, snapshot_ids: Sequence[Any]) -> Dict[str, float]:
    """``key_indicators_json[atr_at_entry]`` by snapshot_id (absent when unrecorded)."""
    ids = sorted({str(i) for i in snapshot_ids if i})
    if not ids or not _has_table(engine, "paper_entry_snapshots"):
        return {}
    from sqlalchemy import text
    out: Dict[str, float] = {}
    with engine.connect() as conn:
        for sid in ids:
            try:
                row = conn.execute(text("SELECT key_indicators_json FROM paper_entry_snapshots "
                                        "WHERE snapshot_id = :i"), {"i": sid}).fetchone()
                v = _finite((json.loads(row[0]) or {}).get(ENTRY_ATR_KEY)) if row and row[0] else None
            except Exception:  # noqa: BLE001
                v = None
            if v is not None and v > 0:
                out[sid] = v
    return out


def load_backtest_trades(path: Optional[str]) -> Optional[List[Dict[str, Any]]]:
    if not path:
        return None
    with open(path, encoding="utf-8") as fh:
        return normalize_backtest_trades(json.load(fh))


def collect(start: Optional[date], end: Optional[date], *, backtest: Optional[List[Dict[str, Any]]] = None,
            store: Any = None, match_sessions: int = DEFAULT_MATCH_SESSIONS,
            entry_gap: float = DEFAULT_ENTRY_GAP, atr_multiple: float = ATR_STOP_MULTIPLE,
            today: Optional[date] = None) -> Dict[str, Any]:
    """Read the paper ledger (read-only store) and stored bars, then ``build_report``."""
    from scripts.feature_freeze_status import _read_open_pipeline_rows

    if store is None:
        from data.paper_account_store import PaperAccountStore
        store = PaperAccountStore(readonly=True)
    all_closed = store.get_full_closed_trades(limit=1_000_000)
    own, excluded = pipeline_owned(all_closed)
    open_rows = _read_open_pipeline_rows(store)
    end = end or today or datetime.now(_ET).date()
    entries = [d for d in (_et_date(t.get("entry_ts")) for t in [*own, *open_rows]) if d is not None]
    bt_entries = [b["entry_day"] for b in (backtest or []) if b["entry_day"] is not None]
    start = start or (min(entries + bt_entries) if (entries or bt_entries) else end)
    recorded = read_recorded_entry_atr(store.engine, [t.get("entry_snapshot_id") for t in [*own, *open_rows]])
    for t in [*own, *open_rows]:
        t["entry_atr_recorded"] = recorded.get(str(t.get("entry_snapshot_id") or ""))
    symbols = {str(t.get("symbol") or "").upper() for t in [*own, *open_rows]} | {"SPY"}
    symbols |= {b["symbol"] for b in (backtest or [])}
    since = start - timedelta(days=_BARS_LOOKBACK_DAYS)
    bars = read_bars(store.engine, sorted(s for s in symbols if s), since)
    return build_report(closed=own, open_rows=open_rows, all_pipeline_closed=own, bars_by_symbol=bars,
                        backtest=backtest, start=start, end=end, match_sessions=match_sessions,
                        entry_gap=entry_gap, atr_multiple=atr_multiple, excluded_count=len(excluded))


# --------------------------------------------------------------------------
# output
# --------------------------------------------------------------------------

def _pct(v: Any, nd: int = 1) -> str:
    f = _finite(v)
    return "n/a" if f is None else f"{f * 100:+.{nd}f}%"


def _num(v: Any, nd: int = 2) -> str:
    f = _finite(v)
    return "n/a" if f is None else f"{f:.{nd}f}"


def _stats_line(label: str, s: Optional[Dict[str, Any]]) -> str:
    if not s:
        return f"  {label}: unavailable"
    wr = "n/a" if s["win_rate"] is None else f"{s['win_rate'] * 100:.0f}%"
    be = "n/a" if s["breakeven_win_rate"] is None else f"{s['breakeven_win_rate'] * 100:.0f}%"
    return (f"  {label}: n={s['n']} win rate {wr} | avg win {_pct(s['avg_win'])} | avg loss "
            f"{_pct(s['avg_loss'])} | payoff {_num(s['payoff_ratio'])} | break-even win rate {be}")


def _gap_label(gap: str, t: Dict[str, Any]) -> str:
    if gap != "stop_not_applied":
        return gap
    st = t["stop"]
    live = {True: "stop demonstrably live", None: "unknown whether stop was active"}
    return f"stop_not_applied ({st['first_breach_date']}, {live[st['stop_rule_live']]})"


def format_text(rep: Dict[str, Any]) -> str:
    w = rep["window"]
    lines = [f"Paper vs backtest reconciliation ({rep['strategy_id']}), entries {w['start']} .. {w['end']}",
             f"  ATR stop {rep['params']['atr_multiple']} x ATR{rep['params']['atr_length']} (pre-entry bars); "
             f"match within {rep['params']['match_sessions']} sessions; entry gap > "
             f"{rep['params']['entry_gap'] * 100:.1f}%"]
    if rep["backtest_note"]:
        lines.append(f"  NOTE: {rep['backtest_note']}")
    if rep["excluded_pipeline_trades"]:
        lines.append(f"  {rep['excluded_pipeline_trades']} operator-excluded trade(s) left out")
    lines.append("")
    lines.append(f"  {'symbol':<7}{'entry':<11}{'exit':<11}{'reason':<13}{'ret':>8}{'SPY':>8}{'sess':>5}"
                 f"{'stop':>9}{'MAE':>8}  backtest / gaps")
    for t in rep["trades"]:
        m = t["backtest_match"]
        bt = (f"bt {m['entry_day']}->{m['exit_day'] or 'open'} {_pct(m['return_gross'])}" if m else
              ("bt none" if rep["backtest_supplied"] else "bt n/a"))
        lines.append(
            f"  {t['symbol']:<7}{t['entry_date']:<11}{(t['exit_date'] or 'open'):<11}"
            f"{(t['exit_reason'] or '-'):<13}{_pct(t['return_gross']):>8}{_pct(t['spy_return']):>8}"
            f"{(str(t['holding_sessions']) if t['holding_sessions'] is not None else '-'):>5}"
            f"{_num(t['stop']['stop_level']):>9}{_pct(t['mae_before_exit']) if t['mae_measured'] is not None else '-':>8}"
            f"  {bt}{(' | ' + ', '.join(_gap_label(g, t) for g in t['gaps'])) if t['gaps'] else ''}")
    if rep["missing_in_live"]:
        lines.append("")
        lines.append(f"  Backtest trades with no live twin ({len(rep['missing_in_live'])}):")
        for b in rep["missing_in_live"]:
            lines.append(f"    {b['symbol']:<7}{b['entry_day']} -> {b['exit_day']} {b['reason']} "
                         f"{_pct(b['return_gross'])}")
    s = rep["summary"]
    lines += ["", "Summary",
              f"  live: {s['live']['closed']} closed, {s['live']['open']} open"]
    lines.append(_stats_line("live gross", s["live"]["gross"]))
    lines.append(_stats_line("live net  ", s["live"]["net"]))
    if s["backtest"] is not None:
        lines.append(_stats_line("bt gross  ", s["backtest"]["gross"]))
        lines.append(_stats_line("bt net    ", s["backtest"]["net"]))
    lines.append("  gaps: " + ", ".join(f"{k}={'n/a' if v is None else v}" for k, v in s["gap_counts"].items()))
    lines.append("  exit rules first fired (ET exit date, whole main_pipeline history):")
    for reason, h in s["exit_rule_history"].items():
        lines.append(f"    {reason:<14} first {h['first_exit']}  last {h['last_exit']}  n={h['count']}")
    m = s["live_losers_mae"]
    lines.append(f"  live losers' max adverse excursion before exit (post-fill: entry-session close, later lows): "
                 f"{m['measured']}/{m['losers']} measured, mean {_pct(m['mean'])}, worst {_pct(m['worst'])}")
    lines.append(f"    whole-day-low version (includes pre-fill entry-day low): mean {_pct(m['whole_day_low_mean'])}, "
                 f"worst {_pct(m['whole_day_low_worst'])}")
    lines += ["", "Caveats:"] + [f"  - {c}" for c in rep["caveats"]]
    return "\n".join(lines)


def _json_default(o: Any) -> Any:
    if isinstance(o, (date, datetime, pd.Timestamp)):
        return o.isoformat()
    if isinstance(o, np.generic):
        return o.item()
    return str(o)


def _clean(o: Any) -> Any:
    if isinstance(o, dict):
        return {k: _clean(v) for k, v in o.items()}
    if isinstance(o, list):
        return [_clean(v) for v in o]
    return _nan_to_none(o)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--start", type=lambda s: date.fromisoformat(s), default=None)
    p.add_argument("--end", type=lambda s: date.fromisoformat(s), default=None)
    p.add_argument("--backtest-trades", default=None,
                   help="JSON list of SimResult.trades-shaped dicts from a paper-rules replay run")
    p.add_argument("--match-sessions", type=int, default=DEFAULT_MATCH_SESSIONS)
    p.add_argument("--entry-gap", type=float, default=DEFAULT_ENTRY_GAP)
    p.add_argument("--atr-multiple", type=float, default=ATR_STOP_MULTIPLE)
    p.add_argument("--json", action="store_true")
    args = p.parse_args(argv)
    try:
        backtest = load_backtest_trades(args.backtest_trades)
    except (OSError, ValueError) as exc:
        print(f"cannot read --backtest-trades: {exc}", file=sys.stderr)
        return 2
    rep = collect(args.start, args.end, backtest=backtest, match_sessions=args.match_sessions,
                  entry_gap=args.entry_gap, atr_multiple=args.atr_multiple)
    if args.json:
        print(json.dumps(_clean(rep), indent=2, default=_json_default))
    else:
        print(format_text(rep))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
