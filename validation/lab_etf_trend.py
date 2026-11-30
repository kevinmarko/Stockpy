"""Paper lab L4: 12-month trend across ten asset-class ETFs vs a fixed 60/40.

The arm rules are the registered ones in ``docs/experiments/l4_etf_trend.md``
(operator OK 2026-11-30); the choices that file left open are its dated note
of 2026-11-30, and each constant below names the item it implements. The
accounting, the cost model and the timing convention are
``validation/lab_books.py``'s, reused unchanged (``simulate_book``,
``month_end_signal_days``, ``fill_days``).

Pure pandas/numpy plus an injected cost model: no network, no database.

Arms
----
* ``sixty_forty`` (control): 60% SPY, 40% IEF, reset at every monthly fill.
* ``trend`` (treatment): each of the nine risk ETFs owns a slot whose weight
  is inverse to its 60-session volatility, normalized to 100%. A slot holds
  its ETF when the ETF's 12-month total return is strictly higher than BIL's,
  otherwise BIL (the cash leg). Fully invested.

Timing (``lab_README.md`` phase-1 choice 2)
------------------------------------------
Signal at the last session of each month (scores use adjusted closes up to
and including it), fill at the next session's close, returns from the session
after. Both arms start on the first month-end on which all ten ETFs have a
12-month return and all nine risk ETFs a 60-session volatility, so d_t is
read over the same days for both.

A missing input is never filled in (CONSTRAINT #4): a risk ETF without one
gets no slot that month and the other slots are renormalized (graduated
degrade); without BIL's 12-month return no slot can be decided, so that
month has no fill and the book is held. Either is counted as a short
rebalance, which holds the scheduler's read for the operator.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
import pandas as pd

from validation import lab_books
from validation.lab_books import BookResult, fill_days, month_end_signal_days, simulate_book
from validation.lab_price_books import _later_start, trailing_vol

__all__ = [
    "L4_ETFS",
    "RISK_ETFS",
    "CASH_ETF",
    "L4_BAR_SYMBOLS",
    "L4Params",
    "total_return",
    "inverse_vol_slots",
    "trend_weights",
    "l4_inputs",
    "l4_schedules",
    "build_l4_books",
    "worst_spy_months",
    "SURVIVORSHIP_NOTE",
]

#: The ten ETFs, in the study file's order. BIL is the cash leg.
L4_ETFS: Tuple[str, ...] = ("SPY", "EFA", "EEM", "IEF", "TLT", "TIP", "GLD", "DBC", "VNQ", "BIL")
CASH_ETF: str = "BIL"
#: The nine risk ETFs that each own a slot.
RISK_ETFS: Tuple[str, ...] = tuple(s for s in L4_ETFS if s != CASH_ETF)
#: The symbol list the bars are fetched for (sorted, so the runner and the
#: sleeve builder share one bars-cache key).
L4_BAR_SYMBOLS: Tuple[str, ...] = tuple(sorted(L4_ETFS))

SURVIVORSHIP_NOTE: str = (
    "the ten ETFs were chosen in 2026 from funds that exist today with history from 2007 or earlier, so "
    "both arms' levels are flattered by hindsight (no closed fund); both arms trade the same ten, so the "
    "bias mostly cancels in d_t (docs/experiments/l4_etf_trend.md, 2026-11-30 note item 13)"
)

Schedule = Dict[pd.Timestamp, Dict[str, float]]


@dataclass(frozen=True)
class L4Params:
    """L4's registered constants (``l4_etf_trend.md``: "Nothing is tuned")."""

    #: 12 months of sessions for the total return (item 3; the 252 convention
    #: of ``allocators/dual_momentum.py`` and ``lab_books.momentum_12_1``).
    lookback: int = 252
    #: Sessions of daily log returns in the volatility window (item 5); all of
    #: them must be finite.
    vol_window: int = 60
    #: The control's fixed weights (the study file's arm table).
    sixty_forty: Tuple[Tuple[str, float], ...] = (("SPY", 0.6), ("IEF", 0.4))
    risk_etfs: Tuple[str, ...] = field(default=RISK_ETFS)
    cash_etf: str = CASH_ETF


# ---------------------------------------------------------------------------
# Scores (closes up to the signal day only)
# ---------------------------------------------------------------------------

def total_return(closes: pd.DataFrame, lookback: int = 252) -> pd.DataFrame:
    """``close_t / close_{t-lookback} - 1`` on dividend-adjusted closes (a
    total return). NaN unless both closes are finite and positive; the value
    on day t reads closes at t and t-lookback only."""
    if lookback < 1:
        raise ValueError("lookback must be at least 1")
    c = closes.where(closes > 0)
    return c / c.shift(lookback) - 1.0


def inverse_vol_slots(vol: pd.Series) -> Dict[str, float]:
    """Slot weights ``(1/vol_i) / sum_j (1/vol_j)`` over the names with a finite,
    non-degenerate volatility (item 6). ``{}`` when none has one."""
    v = pd.Series(vol, dtype=float).replace([np.inf, -np.inf], np.nan).dropna()
    v = v[v >= lab_books._DEGENERATE_STD]
    if v.empty:
        return {}
    inv = 1.0 / v
    total = float(inv.sum())
    return {str(k): float(x / total) for k, x in inv.items()}


def trend_weights(tr: pd.Series, vol: pd.Series, params: L4Params = L4Params()) -> Dict[str, Any]:
    """The trend arm's target for one signal day from that day's 12-month total
    returns ``tr`` and 60-session volatilities ``vol`` (both indexed by symbol).

    Returns ``{"weights": {symbol: weight} | None, "in_trend": [...],
    "to_cash": [...], "missing": [...]}``. ``weights`` is None when BIL's
    12-month return is missing (no slot can be decided). A risk ETF missing
    either input is listed in ``missing`` and gets no slot.
    """
    tr = pd.Series(tr, dtype=float)
    vol = pd.Series(vol, dtype=float)
    cash = params.cash_etf
    cash_tr = tr.get(cash, np.nan)
    missing: List[str] = []
    measured: Dict[str, float] = {}
    for sym in params.risk_etfs:
        t, v = tr.get(sym, np.nan), vol.get(sym, np.nan)
        if not (np.isfinite(t) and np.isfinite(v) and v >= lab_books._DEGENERATE_STD):
            missing.append(sym)
            continue
        measured[sym] = float(v)
    out: Dict[str, Any] = {"weights": None, "in_trend": [], "to_cash": [], "missing": missing}
    if not np.isfinite(cash_tr):
        out["reason"] = f"{cash}'s 12-month return is missing: no slot can be decided"
        return out
    slots = inverse_vol_slots(pd.Series(measured))
    if not slots:
        out["reason"] = "no risk ETF has both inputs"
        return out
    weights: Dict[str, float] = {}
    for sym in params.risk_etfs:
        if sym not in slots:
            continue
        # Strictly higher than BIL's (item 4): a tie goes to the cash leg.
        if float(tr[sym]) > float(cash_tr):
            weights[sym] = weights.get(sym, 0.0) + slots[sym]
            out["in_trend"].append(sym)
        else:
            weights[cash] = weights.get(cash, 0.0) + slots[sym]
            out["to_cash"].append(sym)
    out["weights"] = weights
    return out


# ---------------------------------------------------------------------------
# Schedules (no returns)
# ---------------------------------------------------------------------------

def l4_inputs(closes: pd.DataFrame, params: L4Params = L4Params()) -> Tuple[pd.DataFrame, pd.DataFrame]:
    """``(12-month total return, 60-session volatility)`` for every ETF and
    day, from adjusted closes up to each day."""
    cols = [c for c in L4_ETFS if c in closes.columns]
    c = closes.reindex(columns=cols)
    return (total_return(c, params.lookback),
            trailing_vol(c, params.vol_window, params.vol_window))


def _complete(tr_row: pd.Series, vol_row: pd.Series, params: L4Params) -> bool:
    """All ten ETFs have a 12-month return and all nine risk ETFs a volatility."""
    for sym in params.risk_etfs + (params.cash_etf,):
        if not np.isfinite(tr_row.get(sym, np.nan)):
            return False
    for sym in params.risk_etfs:
        v = vol_row.get(sym, np.nan)
        if not (np.isfinite(v) and v >= lab_books._DEGENERATE_STD):
            return False
    return True


def l4_schedules(closes: pd.DataFrame, params: L4Params = L4Params(), exec_lag: int = 1) -> Dict[str, Any]:
    """Both arms' fill-day targets, from the first complete month-end (item 7).

    ``closes`` are dividend-adjusted closes on the trading calendar (dates by
    symbols; a calendar day with no prices, such as the live builder's
    next-session placeholder, is allowed). Returns ``{"trend": schedule,
    "sixty_forty": schedule, "start_signal_day": Timestamp | None, "log":
    [...], "short_rebalances": int}``. Computes no return.
    """
    cal = pd.DatetimeIndex(closes.index)
    tr, vol = l4_inputs(closes, params)
    signals = month_end_signal_days(cal)
    fills = fill_days(cal, signals, exec_lag)
    trend: Schedule = {}
    sixty: Schedule = {}
    log: List[Dict[str, Any]] = []
    start: Optional[pd.Timestamp] = None
    short = 0
    for s in signals:
        if s not in fills:
            continue
        tr_row = tr.loc[s] if s in tr.index else pd.Series(dtype=float)
        vol_row = vol.loc[s] if s in vol.index else pd.Series(dtype=float)
        if start is None:
            if not _complete(tr_row, vol_row, params):
                continue  # warm-up: not every ETF has 12 months of history yet
            start = s
        decision = trend_weights(tr_row, vol_row, params)
        gap = bool(decision["missing"]) or decision["weights"] is None
        short += int(gap)
        row = {"signal_day": s.strftime("%Y-%m-%d"), "fill_day": fills[s].strftime("%Y-%m-%d"),
               "in_trend": decision["in_trend"], "to_cash": decision["to_cash"],
               "missing": decision["missing"], "traded": decision["weights"] is not None}
        if decision.get("reason"):
            row["reason"] = decision["reason"]
        log.append(row)
        if decision["weights"] is None:
            continue  # held: no fill this month (fail closed)
        trend[fills[s]] = decision["weights"]
        sixty[fills[s]] = {sym: float(w) for sym, w in params.sixty_forty}
    return {"trend": trend, "sixty_forty": sixty, "start_signal_day": start, "log": log,
            "short_rebalances": short}


def coverage(closes: pd.DataFrame, params: L4Params = L4Params(), exec_lag: int = 1) -> Dict[str, Any]:
    """The coverage pass (no return): each ETF's first and last bar, the
    first month all ten are complete, and the months after it with a gap."""
    sch = l4_schedules(closes, params, exec_lag)
    per: List[Dict[str, Any]] = []
    for sym in L4_ETFS:
        s = closes[sym].where(closes[sym] > 0).dropna() if sym in closes.columns else pd.Series(dtype=float)
        per.append({"symbol": sym, "first_bar": s.index[0].strftime("%Y-%m-%d") if len(s) else None,
                    "last_bar": s.index[-1].strftime("%Y-%m-%d") if len(s) else None, "bars": int(len(s))})
    log = sch["log"]
    in_trend = [len(r["in_trend"]) for r in log if r["traded"]]
    return {
        "etfs": per,
        "start_signal_day": sch["start_signal_day"].strftime("%Y-%m-%d") if sch["start_signal_day"] is not None else None,
        "first_fill": min(sch["trend"]).strftime("%Y-%m-%d") if sch["trend"] else None,
        "rebalances": len(log),
        "short_rebalances": sch["short_rebalances"],
        "gaps": [r for r in log if r["missing"] or not r["traded"]],
        "mean_risk_etfs_in_trend": float(np.mean(in_trend)) if in_trend else None,
        "by_rebalance": log,
    }


# ---------------------------------------------------------------------------
# Books
# ---------------------------------------------------------------------------

def build_l4_books(
    closes: pd.DataFrame,
    cost_model: Any,
    *,
    sleeve_cash: float = 5_000.0,
    params: L4Params = L4Params(),
    exec_lag: int = 1,
    trade_prices: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """L4's two arms, net of ``TieredCostModel`` costs (``simulate_book``).

    The comparison starts the session after the later of the arms' first fills
    (both fill on the same day), as for L5 and L6.
    """
    sch = l4_schedules(closes, params, exec_lag)
    books: Dict[str, BookResult] = {
        "trend": simulate_book("trend", closes, sch["trend"], cost_model, sleeve_cash, trade_prices),
        "sixty_forty": simulate_book("sixty_forty", closes, sch["sixty_forty"], cost_model, sleeve_cash,
                                     trade_prices),
    }
    return {"books": books,
            "schedules": {"trend": sch["trend"], "sixty_forty": sch["sixty_forty"]},
            "comparison_start": _later_start(books["trend"], books["sixty_forty"]),
            "start_signal_day": sch["start_signal_day"], "log": sch["log"],
            "short_rebalances": sch["short_rebalances"], "params": params}


# ---------------------------------------------------------------------------
# Exploratory: the arms in SPY's worst months
# ---------------------------------------------------------------------------

def worst_spy_months(spy: pd.Series, arms: Dict[str, pd.Series], calendar: pd.DatetimeIndex,
                     start: Optional[pd.Timestamp], frac: float = 0.10) -> Dict[str, Any]:
    """Each arm's return in SPY's worst ``frac`` of complete calendar months
    of the window (item 17; exploratory).

    A month counts only when every arm and SPY have a return on every one of
    its sessions from ``start`` and the calendar has a later session, so a
    partial first or last month is left out. The worst months are the
    ``floor(frac * n)`` (at least 1) with the lowest compounded SPY return,
    ties broken by date. Returns each arm's mean monthly return and its
    compounded return over those months.
    """
    cal = pd.DatetimeIndex(calendar)
    frame = pd.concat([pd.Series(spy, dtype=float).rename("SPY")]
                      + [pd.Series(v, dtype=float).rename(k) for k, v in arms.items()], axis=1)
    frame = frame.reindex(cal)
    if start is not None:
        frame = frame.loc[pd.Timestamp(start):]
        cal_w = cal[cal >= pd.Timestamp(start)]
    else:
        cal_w = cal
    if frame.empty:
        return {"months": 0, "k": 0, "worst": [], "arms": {}, "reason": "no days in the window"}
    final = cal[-1]
    periods = cal_w.to_period("M")
    rows = []
    for period in sorted(set(periods)):
        days = cal_w[periods == period]
        if days[-1] == final:
            continue  # the month is not complete yet
        if cal[cal.to_period("M") == period][0] < days[0]:
            continue  # the window starts mid-month
        y, m = period.year, period.month
        block = frame.loc[days]
        if block.isna().to_numpy().any():
            continue
        rows.append({"month": f"{y:04d}-{m:02d}", **{c: float((1.0 + block[c]).prod() - 1.0) for c in frame.columns}})
    n = len(rows)
    if n == 0:
        return {"months": 0, "k": 0, "worst": [], "arms": {}, "reason": "no complete month in the window"}
    k = max(1, math.floor(frac * n + 1e-9))
    worst = sorted(rows, key=lambda r: (r["SPY"], r["month"]))[:k]
    summary = {}
    for c in ["SPY"] + list(arms):
        vals = np.array([r[c] for r in worst], dtype=float)
        summary[c] = {"mean_monthly": float(vals.mean()), "compounded": float(np.prod(1.0 + vals) - 1.0)}
    return {"months": n, "k": k, "worst": [r["month"] for r in worst], "arms": summary}
