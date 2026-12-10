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

Operator decisions of 2026-11-30 (the study file's second dated note of that
day, registered before any L4 data was read)
---------------------------------------------------------------------------
* **The control is a risk-matched 60/40** (``sixty_forty``): at each signal day
  the 60/40 mix is diluted with BIL so its trailing 60-session volatility equals
  the trend book's, with weights set from closes up to the signal day only and
  never above 100% 60/40 (:func:`risk_matched_control`). The unscaled 60/40 is
  kept as a disclosed secondary book (``sixty_forty_raw``, backtest only).
* **Guard B for L4 is 20 seeded random in/out rules** on the same nine slots
  (:func:`random_rule_schedules`, :func:`random_rule_guard`).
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
    "book_log_vol",
    "risk_matched_control",
    "in_shares",
    "random_rule_seed",
    "random_rule_schedules",
    "random_rule_guard",
    "RANDOM_RULES_N",
    "TREND_SLEEVE_ID",
]

#: The ten ETFs, in the study file's order. BIL is the cash leg.
L4_ETFS: Tuple[str, ...] = ("SPY", "EFA", "EEM", "IEF", "TLT", "TIP", "GLD", "DBC", "VNQ", "BIL")
CASH_ETF: str = "BIL"
#: The nine risk ETFs that each own a slot.
RISK_ETFS: Tuple[str, ...] = tuple(s for s in L4_ETFS if s != CASH_ETF)
#: The symbol list the bars are fetched for (sorted, so the runner and the
#: sleeve builder share one bars-cache key).
L4_BAR_SYMBOLS: Tuple[str, ...] = tuple(sorted(L4_ETFS))

#: Item 13 as corrected by the second 2026-11-30 note (review finding lr014):
#: the arms do NOT trade the same funds, so the hindsight does not cancel.
SURVIVORSHIP_NOTE: str = (
    "the ten ETFs were chosen in 2026 from funds that exist today with history from 2007 or earlier "
    "(no closed fund), so every arm's level is flattered by hindsight. The bias does NOT cancel in d_t: "
    "the control (60/40, diluted with BIL) holds only SPY, IEF and BIL, while trend also holds EFA, EEM, "
    "TLT, TIP, GLD, DBC and VNQ, so any hindsight in choosing those seven favours the trend arm and "
    "biases d_t toward the treatment by an amount this read cannot measure "
    "(docs/experiments/l4_etf_trend.md, second 2026-11-30 note, correcting item 13)"
)

#: The trend arm's sleeve id: the random rules' seeds are derived from it
#: (decision 1, second 2026-11-30 note).
TREND_SLEEVE_ID: str = "lab/l4_etf_trend/trend"
#: Guard B's number of random in/out rules (decision 1).
RANDOM_RULES_N: int = 20
#: The tag mixed into each random rule's seed, fixed now.
RANDOM_RULE_SEED_TAG: str = "l4 random in/out rule"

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


def book_log_vol(closes: pd.DataFrame, weights: Dict[str, float], day: pd.Timestamp,
                 window: int = 60) -> float:
    """The trailing volatility of a book held at ``weights``: the sample
    standard deviation (ddof 1) of its last ``window`` daily log returns ending
    on ``day``, each ``log(1 + sum_i w_i r_i)`` with ``r_i`` the simple daily
    return of adjusted closes (the book rebalanced to ``weights`` every day).

    The same 60-session window trend uses for its ETF volatilities (item 5),
    with closes up to ``day`` only. NaN unless every name with a nonzero
    weight has all ``window + 1`` closes finite and positive, or when the
    deviation is degenerate (< 1e-12); never filled in."""
    w = {str(k): float(v) for k, v in weights.items() if float(v) != 0.0}
    if not w or day not in closes.index:
        return float("nan")
    pos = int(closes.index.get_loc(day))
    if pos < window:
        return float("nan")
    cols = list(w)
    if any(c not in closes.columns for c in cols):
        return float("nan")
    block = closes[cols].iloc[pos - window:pos + 1].to_numpy(dtype=float)
    if not (np.isfinite(block).all() and (block > 0).all()):
        return float("nan")
    simple = block[1:] / block[:-1] - 1.0
    port = simple @ np.array([w[c] for c in cols], dtype=float)
    if not (port > -1.0).all():
        return float("nan")
    sd = float(np.std(np.log1p(port), ddof=1))
    return sd if math.isfinite(sd) and sd >= lab_books._DEGENERATE_STD else float("nan")


def risk_matched_control(closes: pd.DataFrame, trend: Dict[str, float], day: pd.Timestamp,
                         params: L4Params = L4Params()) -> Dict[str, Any]:
    """The control's target for signal day ``day`` (decision 2, second 2026-11-30
    note): 60/40 diluted with BIL so its trailing volatility equals the trend
    book's, never levered above 100% 60/40.

    ``scale = min(1, vol(trend) / vol(60/40))``, both from :func:`book_log_vol`
    over the same 60 sessions ending on ``day``; the target is ``SPY 0.6 *
    scale, IEF 0.4 * scale, BIL 1 - scale``. BIL's own volatility is left out of
    the match (it is the cash leg). Returns ``{"weights": {...} | None,
    "scale", "trend_vol", "sixty_forty_vol", "reason"?}``; ``weights`` is None
    when either volatility is unmeasurable (the month is then held)."""
    base = {sym: float(wt) for sym, wt in params.sixty_forty}
    tv = book_log_vol(closes, trend, day, params.vol_window)
    cv = book_log_vol(closes, base, day, params.vol_window)
    out: Dict[str, Any] = {"weights": None, "scale": None,
                           "trend_vol": tv if math.isfinite(tv) else None,
                           "sixty_forty_vol": cv if math.isfinite(cv) else None}
    if not (math.isfinite(tv) and math.isfinite(cv)):
        out["reason"] = ("the risk match is unmeasurable: "
                         + ("the trend book" if not math.isfinite(tv) else "60/40")
                         + f" lacks {params.vol_window} whole daily returns")
        return out
    scale = min(1.0, tv / cv)
    weights = {sym: wt * scale for sym, wt in base.items()}
    if 1.0 - scale > 0.0:
        weights[params.cash_etf] = weights.get(params.cash_etf, 0.0) + (1.0 - scale)
    out.update({"weights": weights, "scale": float(scale)})
    return out


def l4_schedules(closes: pd.DataFrame, params: L4Params = L4Params(), exec_lag: int = 1) -> Dict[str, Any]:
    """Every book's fill-day targets, from the first complete month-end (item 7).

    ``closes`` are dividend-adjusted closes on the trading calendar (dates by
    symbols; a calendar day with no prices, such as the live builder's
    next-session placeholder, is allowed). Returns ``{"trend": schedule,
    "sixty_forty": schedule (the risk-matched control, decision 2),
    "sixty_forty_raw": schedule (the unscaled 60/40, a disclosed secondary),
    "start_signal_day": Timestamp | None, "log": [...], "short_rebalances":
    int}``. Computes no return.

    A month with no trend decision (BIL's 12-month return missing) or no
    measurable risk match has no fill for any book: every book keeps its
    holdings, so they stay in step, and the month counts as short.
    """
    cal = pd.DatetimeIndex(closes.index)
    tr, vol = l4_inputs(closes, params)
    signals = month_end_signal_days(cal)
    fills = fill_days(cal, signals, exec_lag)
    trend: Schedule = {}
    sixty: Schedule = {}
    raw: Schedule = {}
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
        control: Dict[str, Any] = {"weights": None, "scale": None}
        if decision["weights"] is not None:
            control = risk_matched_control(closes, decision["weights"], s, params)
        traded = decision["weights"] is not None and control["weights"] is not None
        gap = bool(decision["missing"]) or not traded
        short += int(gap)
        row = {"signal_day": s.strftime("%Y-%m-%d"), "fill_day": fills[s].strftime("%Y-%m-%d"),
               "in_trend": decision["in_trend"], "to_cash": decision["to_cash"],
               "missing": decision["missing"], "traded": traded,
               "control_scale": control.get("scale"), "trend_vol": control.get("trend_vol"),
               "sixty_forty_vol": control.get("sixty_forty_vol")}
        reason = decision.get("reason") or control.get("reason")
        if reason:
            row["reason"] = reason
        log.append(row)
        if not traded:
            continue  # held: no fill this month for any book (fail closed)
        trend[fills[s]] = decision["weights"]
        sixty[fills[s]] = control["weights"]
        raw[fills[s]] = {sym: float(w) for sym, w in params.sixty_forty}
    return {"trend": trend, "sixty_forty": sixty, "sixty_forty_raw": raw, "start_signal_day": start,
            "log": log, "short_rebalances": short}


# ---------------------------------------------------------------------------
# Guard B (decision 1): 20 seeded random in/out rules on the same slots
# ---------------------------------------------------------------------------

def in_shares(log: List[Dict[str, Any]], params: L4Params = L4Params()) -> Dict[str, Optional[float]]:
    """Each risk ETF's share of the traded months in which trend held it, over
    the months it had a slot: ``in / (in + to_cash)``. None for an ETF that
    never had a slot. This is the random rules' per-ETF probability, so they
    match trend's average exposure to each ETF (a property of the null over
    the read's window, never a traded signal)."""
    out: Dict[str, Optional[float]] = {}
    for sym in params.risk_etfs:
        n_in = sum(1 for r in log if r.get("traded") and sym in r.get("in_trend", ()))
        n_out = sum(1 for r in log if r.get("traded") and sym in r.get("to_cash", ()))
        out[sym] = (n_in / (n_in + n_out)) if (n_in + n_out) else None
    return out


def random_rule_seed(k: int, sleeve_id: str = TREND_SLEEVE_ID) -> int:
    """Rule ``k``'s seed (1-based): the first 8 bytes, big-endian, of
    ``sha256("<sleeve_id>|<RANDOM_RULE_SEED_TAG>|<k>")``. Deterministic by rule
    index and sleeve id; no other input."""
    import hashlib

    digest = hashlib.sha256(f"{sleeve_id}|{RANDOM_RULE_SEED_TAG}|{int(k)}".encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big")


def random_rule_schedules(closes: pd.DataFrame, params: L4Params = L4Params(), exec_lag: int = 1,
                          n_rules: int = RANDOM_RULES_N, sleeve_id: str = TREND_SLEEVE_ID,
                          sch: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    """Guard B's 20 random in/out rules (decision 1, second 2026-11-30 note).

    Rule k (``R01``..``R20``) fills on exactly trend's fill days, with exactly
    trend's slots (the same nine inverse-volatility weights, the same missing
    ETFs, the same held months). Only the in/out choice differs: in each
    traded month, ``numpy.random.default_rng(random_rule_seed(k, sleeve_id))``
    draws nine uniforms in ``RISK_ETFS`` order (always nine, a slot missing
    that month included, so later months never shift), and a slot holds its
    ETF when its uniform is below that ETF's :func:`in_shares` value, else it
    goes to BIL. Returns ``{"rules": {id: schedule}, "in_share": {...},
    "seeds": {id: int}}``."""
    if sch is None:
        sch = l4_schedules(closes, params, exec_lag)
    tr, vol = l4_inputs(closes, params)
    share = in_shares(sch["log"], params)
    traded = [r for r in sch["log"] if r.get("traded")]
    # Each traded day's slots depend only on that day's volatilities, never on
    # the rule, so they are computed once per day, not once per rule and day
    # (batch review 16 br022). The draws below are unchanged: same seed, same
    # order, one draw of len(risk_etfs) per traded day per rule.
    day_slots: List[Dict[str, float]] = []
    for r in traded:
        s = pd.Timestamp(r["signal_day"])
        measured = {sym: float(vol.loc[s, sym]) for sym in params.risk_etfs
                    if sym not in r["missing"]}
        day_slots.append(inverse_vol_slots(pd.Series(measured, dtype=float)))
    rules: Dict[str, Schedule] = {}
    seeds: Dict[str, int] = {}
    for k in range(1, int(n_rules) + 1):
        rid = f"R{k:02d}"
        seed = random_rule_seed(k, sleeve_id)
        rng = np.random.default_rng(seed)
        sched: Schedule = {}
        for r, slots in zip(traded, day_slots):
            u = rng.random(len(params.risk_etfs))
            weights: Dict[str, float] = {}
            for j, sym in enumerate(params.risk_etfs):
                if sym not in slots:
                    continue
                p = share.get(sym)
                if p is not None and float(u[j]) < float(p):
                    weights[sym] = weights.get(sym, 0.0) + slots[sym]
                else:
                    weights[params.cash_etf] = weights.get(params.cash_etf, 0.0) + slots[sym]
            sched[pd.Timestamp(r["fill_day"])] = weights
        rules[rid] = sched
        seeds[rid] = seed
    return {"rules": rules, "in_share": share, "seeds": seeds}


def random_rule_guard(trend_book: BookResult, control_book: BookResult, rule_books: Dict[str, BookResult],
                      start: Optional[pd.Timestamp]) -> Dict[str, Any]:
    """Guard B for L4: trend's annualized mean d_t against the control, and the
    same statistic for each random rule against the SAME control over the same
    days (``validation.lab_lottery.window_stats``, L9's own statistic). Passes
    only when trend's value is strictly above the 90th percentile of the 20
    (numpy's default linear interpolation, as L9's bar: above it means beating
    at least 18 of the 20), via ``lab_stats.beats_lottery``. Fails closed when
    any rule or trend is unmeasurable."""
    from validation import lab_stats
    from validation.lab_lottery import window_stats

    t = window_stats(trend_book, control_book, start)
    e_trend = t.get("e_t_mean_annualized")
    values: Dict[str, Optional[float]] = {}
    for rid, b in sorted(rule_books.items()):
        v = window_stats(b, control_book, start).get("e_t_mean_annualized")
        values[rid] = float(v) if v is not None and math.isfinite(float(v)) else None
    good = [v for v in values.values() if v is not None]
    complete = len(good) == len(values) == RANDOM_RULES_N
    p90 = float(np.percentile(good, 90)) if complete else None
    verdict = lab_stats.beats_lottery(e_trend if complete else None, p90)
    if not complete:
        verdict["reason"] = (f"unavailable: {len(good)} of {RANDOM_RULES_N} random rules measurable"
                             if len(values) == RANDOM_RULES_N else
                             f"unavailable: {len(values)} random rules built, {RANDOM_RULES_N} registered")
    verdict.update({
        "basis": ("20 seeded random in/out rules on L4's own slots, each against the risk-matched "
                  "60/40 (docs/experiments/l4_etf_trend.md, second 2026-11-30 note, decision 1)"),
        "window_start": t.get("start"), "window_end": t.get("end"), "days": t.get("days"),
        "rules_e_t_mean_annualized": values,
        "n_beaten": (sum(1 for v in good if e_trend is not None and float(e_trend) > v) if complete else None),
        "n_rules": len(values),
    })
    return verdict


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
    random_rules: int = 0,
) -> Dict[str, Any]:
    """L4's books, net of ``TieredCostModel`` costs (``simulate_book``): the two
    arms (``trend`` and the risk-matched ``sixty_forty``), the unscaled
    ``sixty_forty_raw`` (a disclosed secondary), and with ``random_rules`` > 0
    guard B's random rules (``random_books``).

    The comparison starts the session after the later of the arms' first fills
    (both fill on the same day), as for L5 and L6.
    """
    sch = l4_schedules(closes, params, exec_lag)
    books: Dict[str, BookResult] = {
        "trend": simulate_book("trend", closes, sch["trend"], cost_model, sleeve_cash, trade_prices),
        "sixty_forty": simulate_book("sixty_forty", closes, sch["sixty_forty"], cost_model, sleeve_cash,
                                     trade_prices),
    }
    raw = simulate_book("sixty_forty_raw", closes, sch["sixty_forty_raw"], cost_model, sleeve_cash, trade_prices)
    out: Dict[str, Any] = {
        "books": books, "secondary_books": {"sixty_forty_raw": raw},
        "schedules": {"trend": sch["trend"], "sixty_forty": sch["sixty_forty"],
                      "sixty_forty_raw": sch["sixty_forty_raw"]},
        "comparison_start": _later_start(books["trend"], books["sixty_forty"]),
        "start_signal_day": sch["start_signal_day"], "log": sch["log"],
        "short_rebalances": sch["short_rebalances"], "params": params}
    if random_rules:
        rr = random_rule_schedules(closes, params, exec_lag, n_rules=random_rules, sch=sch)
        out["random_books"] = {rid: simulate_book(rid, closes, rs, cost_model, sleeve_cash, trade_prices)
                               for rid, rs in rr["rules"].items()}
        out["random_rules"] = {"in_share": rr["in_share"], "seeds": rr["seeds"]}
    return out


# ---------------------------------------------------------------------------
# Exploratory: the arms in SPY's worst months
# ---------------------------------------------------------------------------

def worst_spy_months(spy: pd.Series, arms: Dict[str, pd.Series], calendar: pd.DatetimeIndex,
                     start: Optional[pd.Timestamp], frac: float = 0.10,
                     last_month_complete: bool = False) -> Dict[str, Any]:
    """Each arm's return in SPY's worst ``frac`` of complete calendar months
    of the window (item 17; exploratory).

    A month counts only when every arm and SPY have a return on every one of
    its sessions from ``start`` and the calendar has a later session, so a
    partial first or last month is left out. ``last_month_complete`` (the
    runner sets it from the NYSE calendar: the calendar's last day is its
    month's last session) counts the final month too (review finding lr041,
    second 2026-11-30 note). The worst months are the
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
        if days[-1] == final and not last_month_complete:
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
