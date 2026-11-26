"""
InvestYo Quant Platform - Left-tail attribution for the paper-rules replay (backlog F4)
=====================================================================================
A READ-ONLY, IN-SAMPLE DIAGNOSTIC. It changes no live paper rule, setting, gate
threshold, window, variant or trial count, and nothing in the live pipeline imports it.

Why it exists
-------------
The V3X live paper-rules configuration (calibrated HMM + 3 entries/day + 2/sector +
2.5x ATR14 stop with a 5-day cooldown + the 0.10 20-day run-up cap) is an honest FAIL
in the 2026-11-21 Mac run (``docs/VALIDATION_STRATEGY_FIX_LOG.md``: Sharpe 0.33,
DSR 0.92, skew -2.96, kurtosis 106) while ``paper_rules_family`` passes. This module
asks *where the left tail comes from*:

1. **Trades** (:func:`trade_ledger`, :func:`attribute_worst_trades`): every closed and
   open-at-end trade of a replay, enriched with what the rules saw at the decision
   (score, 20-day run-up, regime multiplier, entry ATR, weight) and what happened while
   it was held (stop level, guard-blocked stop days, overnight gaps, gap through the
   stop, missing / stale / jumping bars). The worst ``tail_quantile`` of trades (by P&L
   as a share of equity) get one primary cause and every applicable tag, grouped into
   the brief's buckets: ``entry_rule``, ``exit_rule``, ``gap_risk``, ``position_size``,
   ``data_quality`` or ``ordinary``.
2. **Days** (:func:`position_daily_pnl`, :func:`attribute_worst_days`): the worst
   ``day_quantile`` of daily returns, each decomposed into the positions that moved it,
   with a reconciliation residual against the simulator's own equity (shown, never
   dropped).
3. **Moments** (:func:`moment_decomposition`): skew / kurtosis on all days versus on
   active days only. A series that is flat (exactly 0.0) most of the time has a large
   kurtosis by construction (raw kurtosis ~ active-day kurtosis / active share), so a
   kurtosis of 106 on a mostly-flat replay is not by itself evidence of catastrophic
   trades. Plus a leave-worst-k-days-out table.
4. **Rule sensitivity** (:func:`rule_sensitivity`): Sharpe / PSR(0) / DSR(family
   trials) / skew / kurtosis / MaxDD with one candidate rule toggled at a time, on the
   same inputs. Toggling the stop's price-ratio guard patches
   ``paper_rules_replay.STOP_MIN_PRICE_RATIO`` / ``STOP_MAX_PRICE_RATIO`` inside a
   context manager and restores them. The earnings blackout has no point-in-time
   source and is reported as not replayable, never guessed.

MULTIPLE-TESTING WARNING: every toggle row is another look at the same 20 years. A row
that "improves" Sharpe is a hypothesis for a pre-registered forward study (S2 / S3),
not a validated improvement and not a reason to change a live rule.

Data
----
``--source fmp`` reuses ``scripts/refresh_validations.py`` exactly: FMP
dividend-adjusted bars for ``PAPER_RULES_UNIVERSE`` (``_download_closes``), then
``_compute_paper_rules_family`` (the real ``SignalAggregator`` score panel and the
point-in-time HMM from the local macro store). It needs ``FMP_API_KEY``, the network
and the macro store: run it on the operator's machine.
``--source synthetic`` is a seeded synthetic market with planted catastrophic trades.
It exercises every code path and is labelled synthetic in every output; its numbers
say nothing about V3X.

Usage::

    python -m validation.paper_rules_tail_attribution --help
    python -m validation.paper_rules_tail_attribution --source synthetic
    python -m validation.paper_rules_tail_attribution --source fmp --start 2005-01-01
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Dict, Iterator, List, Mapping, Optional, Sequence, Tuple

import numpy as np
import pandas as pd
from scipy.stats import norm

from validation import paper_rules_replay as prr

DIAGNOSTIC_LABEL = (
    "IN-SAMPLE DIAGNOSTIC, not a validated improvement: every toggle and attribution is "
    "computed on the same history it describes (multiple-testing risk). No live rule, "
    "setting, threshold or trial count is changed by this tool."
)

DEFAULT_TAIL_QUANTILE = 0.02   # worst ~2% of trades
DEFAULT_DAY_QUANTILE = 0.01    # worst ~1% of days
# Data-quality heuristics (a flag for a human to look at, not a verdict).
JUMP_THRESHOLD = 0.40          # |close-to-close| move at or above this inside a hold ...
# ... is a SUSPECT BAR (data quality) only if it looks like a bad or mis-adjusted bar:
# it reverts to within JUMP_REVERT_BAND of the pre-jump close within JUMP_REVERT_SESSIONS,
# or (1 + move) is within SPLIT_RATIO_TOL of a common split ratio. A jump that persists is
# a real move (a crash is not a data error) and is left to the other tags.
JUMP_REVERT_SESSIONS = 5
JUMP_REVERT_BAND = 0.10
SPLIT_RATIOS = (0.5, 1.0 / 3.0, 0.25, 2.0, 3.0, 4.0)
SPLIT_RATIO_TOL = 0.02
STALE_RUN_SESSIONS = 5         # this many identical consecutive closes inside a hold
# Overnight gap called "large" (possible earnings / event): at or beyond this many entry
# ATRs, or this fraction of the prior close, whichever is smaller.
LARGE_GAP_ATR = 3.0
LARGE_GAP_FRACTION = 0.08
# A position whose entry weight is at or above this quantile of all the replay's
# entries is "oversized" for the attribution.
OVERSIZED_WEIGHT_QUANTILE = 0.90
# An entry whose run-up is at or above this share of the cap is "near the cap".
RUNUP_NEAR_CAP_SHARE = 0.75
LOW_REGIME_MULTIPLIER = 0.5
# A re-entry within this many calendar days of the cooldown's end after a stop.
REENTRY_WINDOW_DAYS = 10
# The stop guard is the primary cause when at least this share of the trade's loss came
# after the guard first skipped a stop that would have fired.
GUARD_LOSS_SHARE = 0.25

CAUSE_BUCKET = {
    "data_quality": "data_quality",
    "stop_guard_skip": "exit_rule",
    "gap_through_stop": "gap_risk",
    "large_overnight_gap": "gap_risk",
    "stop_unavailable": "exit_rule",
    "no_stop_rule": "exit_rule",
    "slow_exit": "exit_rule",
    "oversized_position": "position_size",
    "entry_runup_near_cap": "entry_rule",
    "entry_low_regime_multiplier": "entry_rule",
    "entry_reentry_after_stop": "entry_rule",
    "possible_split_ratio_move": "data_quality",
    "ordinary_within_stop_budget": "ordinary",
}


def _fin(x: Any) -> bool:
    try:
        return x is not None and math.isfinite(float(x))
    except (TypeError, ValueError):
        return False


def _none_if_nan(x: Any) -> Optional[float]:
    return float(x) if _fin(x) else None


# ---------------------------------------------------------------------------
# Statistics
# ---------------------------------------------------------------------------

def psr_zero(returns: pd.Series, freq: int = 252) -> Optional[float]:
    """Probabilistic Sharpe ratio against 0 (Bailey & Lopez de Prado 2012): the
    single-trial DSR with ``VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED`` on
    (``validation.metrics.deflated_sharpe_ratio`` returns a legacy 1.0 for one trial
    when the flag is off, which would hide the skew / kurtosis effect this tool is
    about). Same formula and degenerate-denominator guard. None when unmeasurable."""
    r = pd.Series(returns).astype(float).dropna()
    if len(r) < 4:
        return None
    sd = float(r.std())
    if not _fin(sd) or sd < 1e-12:
        return None
    sr_hat = float(r.mean()) / sd
    skew = float(r.skew())
    kurt = float(r.kurtosis()) + 3.0
    den2 = 1.0 - skew * sr_hat + ((kurt - 1.0) / 4.0) * sr_hat ** 2
    if not _fin(den2) or den2 < 1e-24:
        return None
    return float(norm.cdf(sr_hat * math.sqrt(len(r) - 1) / math.sqrt(den2)))


def series_stats(returns: pd.Series, *, n_trials: int = prr.EFFECTIVE_TRIALS,
                 sr_variance: Optional[float] = None) -> Dict[str, Any]:
    """Sharpe (annualized, ``validation.metrics.sharpe_ratio``), PSR(0), DSR deflated
    for ``n_trials`` with ``sr_variance`` (the family's cross-variant Sharpe variance;
    None skips it), skew, EXCESS kurtosis, max drawdown, total return. Unmeasurable
    values are None, never 0.0."""
    from validation.metrics import deflated_sharpe_ratio, sharpe_ratio

    r = pd.Series(returns).astype(float)
    out: Dict[str, Any] = {"n_days": int(len(r)), "sharpe": None, "psr_0": None, "dsr_family": None,
                           "skew": None, "excess_kurtosis": None, "max_drawdown": None,
                           "total_return": None}
    if len(r) == 0:
        return out
    rr = r.dropna()
    sr = float(sharpe_ratio(rr, freq=252)) if len(rr) >= 2 else float("nan")
    out["sharpe"] = _none_if_nan(sr)
    out["psr_0"] = psr_zero(rr)
    if len(rr) > 3:
        out["skew"] = _none_if_nan(rr.skew())
        out["excess_kurtosis"] = _none_if_nan(rr.kurtosis())
    out["max_drawdown"] = _none_if_nan(prr._max_drawdown(r))
    out["total_return"] = _none_if_nan((1.0 + r.fillna(0.0)).prod() - 1.0)
    if (sr_variance is not None and _fin(sr) and out["skew"] is not None
            and out["excess_kurtosis"] is not None and n_trials > 1):
        out["dsr_family"] = _none_if_nan(deflated_sharpe_ratio(
            sr_observed=sr, n_trials=int(n_trials), sr_variance=float(sr_variance),
            skew=out["skew"], kurtosis=out["excess_kurtosis"] + 3.0,
            n_observations=int(len(rr)), freq=252))
    return out


# ---------------------------------------------------------------------------
# Trade ledger
# ---------------------------------------------------------------------------

def _max_run_of_equal(values: np.ndarray) -> int:
    best = run = 0
    prev = None
    for v in values:
        if _fin(v) and prev is not None and _fin(prev) and v == prev:
            run += 1
        else:
            run = 1 if _fin(v) else 0
        best = max(best, run)
        prev = v
    return best


def suspect_bar_days(close: np.ndarray, lo: int, hi: int) -> Tuple[int, int]:
    """``(reverting_jumps, split_ratio_moves)`` for rows i in [lo, hi].

    A close-to-close move of at least ``JUMP_THRESHOLD`` is a *reverting jump* (a bad
    bar: data quality) when a close within ``JUMP_REVERT_SESSIONS`` returns to within
    ``JUMP_REVERT_BAND`` of the pre-jump close; it is counted once (the reversal leg is
    skipped) and the check may look past ``hi``. A jump that persists and whose ratio is
    within ``SPLIT_RATIO_TOL`` of a common split ratio is a *split-ratio move*: possibly
    a mis-adjusted split, but price alone cannot tell it from a real 50% crash, so it is
    only an informational tag, never the primary cause ahead of the other rules."""
    reverting = split_like = 0
    i = max(lo, 1)
    while i <= hi:
        a, b = close[i - 1], close[i]
        if not (_fin(a) and a > 0 and _fin(b) and b > 0) or abs(b / a - 1.0) < JUMP_THRESHOLD:
            i += 1
            continue
        later = close[i + 1:i + 1 + JUMP_REVERT_SESSIONS]
        back = [h for h, c in enumerate(later) if _fin(c) and c > 0 and abs(c / a - 1.0) <= JUMP_REVERT_BAND]
        if back:
            reverting += 1
            i += back[0] + 2  # skip the reversal leg
            continue
        if any(abs((b / a) / r - 1.0) <= SPLIT_RATIO_TOL for r in SPLIT_RATIOS):
            split_like += 1
        i += 1
    return reverting, split_like


def trade_ledger(sim: prr.SimResult, market: prr.ReplayMarket, regime: prr.RegimeInputs,
                 spec: prr.VariantSpec) -> pd.DataFrame:
    """One row per trade (closed ones from ``sim.trades``, then ``sim.open_at_end``
    marked at their last close, ``exit_reason == "open_at_end"``).

    Decision-date fields are read on the row before the fill (decisions at the close
    of day i fill at the open of i+1): ``score`` (live-rounded), ``runup_20d``,
    ``regime_multiplier``, ``entry_atr`` and ``equity_at_decision``.
    ``weight`` = notional at the fill / equity at the decision close (approximate:
    the simulator sizes on the fill-day open equity).

    Hold-path fields (decision days = the entry day through the day before the exit):
    ``stop_level`` (entry - multiple x entry ATR; NaN without a stop rule or an ATR),
    ``stop_breach_days`` (closes at or below the stop inside the price-ratio guard),
    ``guard_blocked_stop_days`` (closes at or below the stop that the guard skipped
    because close / entry was outside [STOP_MIN_PRICE_RATIO, STOP_MAX_PRICE_RATIO]),
    ``loss_after_guard_block`` (shares x (first guard-blocked close - exit price): the
    loss the guard let through; 0.0 when it never blocked),
    ``suspect_bar_days`` / ``split_ratio_moves`` (:func:`suspect_bar_days`),
    ``worst_overnight_gap`` (min open / previous mark - 1, fill-day gaps included),
    ``gap_through_stop`` (an open at or below the stop after a mark above it),
    ``exit_fill_gap_atr`` (decision close - exit open, in entry ATRs; stop exits),
    ``missing_close_days``, ``max_stale_run``, ``max_abs_close_move`` and
    ``score_missing_days``. ``budget_loss`` = shares x multiple x ATR + fees (what
    the stop is meant to cap); ``excess_loss`` = max(0, -pnl - budget_loss).
    """
    dates = pd.DatetimeIndex(market.scores.index)
    tickers = list(market.scores.columns)
    pos_of = {d: i for i, d in enumerate(dates)}
    col_of = {t: j for j, t in enumerate(tickers)}
    S = prr.rounded_scores(market.scores.reindex(index=dates, columns=tickers).to_numpy(dtype=float))
    O = market.open.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    C = market.close.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    A = market.atr.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
    R = (market.runup_20d.reindex(index=dates, columns=tickers).to_numpy(dtype=float)
         if market.runup_20d is not None else np.full((len(dates), len(tickers)), np.nan))
    mult = regime.multiplier.reindex(dates).to_numpy(dtype=float)
    equity = sim.daily["equity"].reindex(dates).to_numpy(dtype=float)
    k = float(spec.atr_stop_multiple)

    rows: List[Dict[str, Any]] = []
    raw = [dict(t, exit_reason=t["reason"]) for t in sim.trades]
    for p in sim.open_at_end:
        last_px = p["last_close"]
        rows_pnl = p["shares"] * (last_px - p["entry_price"]) - p["entry_fee"]
        raw.append({"symbol": p["symbol"], "entry_date": p["entry_date"], "entry_price": p["entry_price"],
                    "exit_date": p["last_date"], "exit_price": last_px, "exit_reason": "open_at_end",
                    "shares": p["shares"], "pnl": rows_pnl, "entry_fee": p["entry_fee"], "exit_fee": 0.0})
    last_stop_exit: Dict[str, pd.Timestamp] = {}
    raw.sort(key=lambda t: (pd.Timestamp(t["entry_date"]), str(t["symbol"])))
    for tid, t in enumerate(raw):
        sym = t["symbol"]
        j = col_of[sym]
        ei = pos_of[pd.Timestamp(t["entry_date"])]
        xi = pos_of[pd.Timestamp(t["exit_date"])]
        di = ei - 1
        is_open = t["exit_reason"] == "open_at_end"
        last_mark = xi if is_open else xi - 1   # last close the position was marked at
        entry = float(t["entry_price"])
        shares = float(t["shares"])
        atr = float(A[di, j]) if di >= 0 and _fin(A[di, j]) and A[di, j] > 0 else float("nan")
        stop = entry - k * atr if k > 0 and _fin(atr) else float("nan")
        # Marks as the simulator carries them: the close, else the last mark, seeded at entry.
        marks: List[float] = []
        prev = entry
        for i in range(ei, last_mark + 1):
            c = C[i, j]
            prev = float(c) if _fin(c) and c > 0 else prev
            marks.append(prev)
        closes = C[ei:last_mark + 1, j]
        breach = guard = 0
        first_guard_close = float("nan")
        if _fin(stop):
            for c in closes:
                if not (_fin(c) and c > 0) or c > stop:
                    continue
                ratio = c / entry
                if ratio < prr.STOP_MIN_PRICE_RATIO or ratio > prr.STOP_MAX_PRICE_RATIO:
                    guard += 1
                    if not _fin(first_guard_close):
                        first_guard_close = float(c)
                else:
                    breach += 1
        # Overnight gaps: the fill-day open vs the decision close, then each open vs the
        # previous mark, through the exit fill.
        gaps: List[float] = []
        gap_through = False
        prev_ref = float(C[di, j]) if di >= 0 and _fin(C[di, j]) and C[di, j] > 0 else float("nan")
        for n_i, i in enumerate(range(ei, xi + 1)):
            o = O[i, j]
            ref = prev_ref if n_i == 0 else marks[n_i - 1] if n_i - 1 < len(marks) else float("nan")
            if _fin(o) and o > 0 and _fin(ref) and ref > 0:
                gaps.append(o / ref - 1.0)
                if n_i > 0 and _fin(stop) and ref > stop and o <= stop:
                    gap_through = True
        exit_gap_atr = float("nan")
        if t["exit_reason"] == "stop_atr" and _fin(atr) and xi - 1 >= 0 and _fin(C[xi - 1, j]):
            exit_gap_atr = (float(C[xi - 1, j]) - float(t["exit_price"])) / atr
        jumps = suspect_bar_days(C[:, j], ei, last_mark)
        moves = []
        for a_, b_ in zip(closes[:-1], closes[1:]):
            if _fin(a_) and a_ > 0 and _fin(b_) and b_ > 0:
                moves.append(b_ / a_ - 1.0)
        fees = float(t["entry_fee"]) + float(t["exit_fee"])
        budget = shares * k * atr + fees if _fin(stop) else float("nan")
        loss = -float(t["pnl"])
        eq_dec = float(equity[di]) if di >= 0 and _fin(equity[di]) else float("nan")
        prev_stop = last_stop_exit.get(sym)
        reentry = bool(prev_stop is not None and spec.cooldown_days > 0
                       and (pd.Timestamp(t["entry_date"]) - prev_stop).days
                       <= spec.cooldown_days + REENTRY_WINDOW_DAYS)
        if t["exit_reason"] == "stop_atr":
            last_stop_exit[sym] = pd.Timestamp(t["exit_date"])
        rows.append({
            "trade_id": tid, "symbol": sym, "entry_date": pd.Timestamp(t["entry_date"]),
            "exit_date": pd.Timestamp(t["exit_date"]), "exit_reason": t["exit_reason"],
            "holding_sessions": int(xi - ei), "entry_price": entry, "exit_price": float(t["exit_price"]),
            "shares": shares, "pnl": float(t["pnl"]),
            "entry_fee": float(t["entry_fee"]), "exit_fee": float(t["exit_fee"]),
            "return_pct": float(t["exit_price"]) / entry - 1.0,
            "equity_at_decision": eq_dec,
            "pnl_pct_equity": float(t["pnl"]) / eq_dec if _fin(eq_dec) and eq_dec > 0 else float("nan"),
            "weight": shares * entry / eq_dec if _fin(eq_dec) and eq_dec > 0 else float("nan"),
            "score": float(S[di, j]) if di >= 0 else float("nan"),
            "runup_20d": float(R[di, j]) if di >= 0 else float("nan"),
            "regime_multiplier": float(mult[di]) if di >= 0 else float("nan"),
            "entry_atr": atr, "entry_atr_pct": atr / entry if _fin(atr) else float("nan"),
            "stop_level": stop,
            "min_close_ratio": float(np.nanmin(closes / entry)) if np.isfinite(closes).any() else float("nan"),
            "stop_breach_days": int(breach), "guard_blocked_stop_days": int(guard),
            # Loss taken AFTER the guard first skipped a stop that would have fired: the
            # part of the loss the guard is responsible for (the rest was already taken).
            "loss_after_guard_block": (shares * (first_guard_close - float(t["exit_price"]))
                                       if _fin(first_guard_close) else 0.0),
            "worst_overnight_gap": float(min(gaps)) if gaps else float("nan"),
            "gap_through_stop": bool(gap_through), "exit_fill_gap_atr": exit_gap_atr,
            "missing_close_days": int((~np.isfinite(closes)).sum()),
            "max_stale_run": int(_max_run_of_equal(closes)),
            "max_abs_close_move": float(max(abs(m) for m in moves)) if moves else float("nan"),
            "suspect_bar_days": int(jumps[0]), "split_ratio_moves": int(jumps[1]),
            "score_missing_days": int((~np.isfinite(S[ei:last_mark + 1, j])).sum()),
            "budget_loss": budget,
            "excess_loss": max(0.0, loss - budget) if _fin(budget) else float("nan"),
            "reentry_after_stop": reentry,
        })
    return pd.DataFrame(rows)


# ---------------------------------------------------------------------------
# Attribution
# ---------------------------------------------------------------------------

def trade_tags(row: Mapping[str, Any], spec: prr.VariantSpec, *, oversized_weight: float) -> List[str]:
    """Every attribution tag that applies to one ledger row, in precedence order (the
    first is the primary cause). Precedence: data quality > stop guard skip > gap
    through the stop / large overnight gap > stop unavailable / no stop rule > slow
    exit > position size > entry rules > a possible split-ratio move > ordinary loss
    within the stop budget. The stop
    guard ranks ahead of the gap only when ``GUARD_LOSS_SHARE`` of the loss came after
    it first skipped the stop."""
    tags: List[str] = []
    if (row["missing_close_days"] > 0 or row["max_stale_run"] >= STALE_RUN_SESSIONS
            or row["suspect_bar_days"] > 0):
        tags.append("data_quality")
    # The guard is the primary exit-rule cause only when a material part of the loss
    # (GUARD_LOSS_SHARE) came after it first skipped the stop; a gap that took the
    # loss in one move is gap risk, whatever the guard did afterwards.
    loss = -float(row["pnl"])
    guard_material = (row["guard_blocked_stop_days"] > 0 and loss > 0
                      and row["loss_after_guard_block"] >= GUARD_LOSS_SHARE * loss)
    if guard_material:
        tags.append("stop_guard_skip")
    if row["gap_through_stop"] or (_fin(row["exit_fill_gap_atr"]) and row["exit_fill_gap_atr"] >= 1.0):
        tags.append("gap_through_stop")
    if row["guard_blocked_stop_days"] > 0 and not guard_material:
        tags.append("stop_guard_skip")
    gap = row["worst_overnight_gap"]
    atr_pct = row["entry_atr_pct"]
    gap_bar = min(LARGE_GAP_FRACTION, LARGE_GAP_ATR * atr_pct) if _fin(atr_pct) else LARGE_GAP_FRACTION
    if _fin(gap) and gap <= -gap_bar:
        tags.append("large_overnight_gap")
    k_ref = spec.atr_stop_multiple if spec.atr_stop_multiple > 0 else prr.ATR_STOP_MULTIPLE
    deep = (_fin(atr_pct) and _fin(row["return_pct"]) and row["return_pct"] < -k_ref * atr_pct)
    if spec.atr_stop_multiple > 0 and not _fin(row["stop_level"]):
        tags.append("stop_unavailable")
    if spec.atr_stop_multiple <= 0 and deep:
        tags.append("no_stop_rule")
    if (row["exit_reason"] in ("risk_reduce", "open_at_end") and deep
            and row["guard_blocked_stop_days"] == 0 and spec.atr_stop_multiple > 0
            and _fin(row["stop_level"])):
        tags.append("slow_exit")
    if _fin(row["weight"]) and _fin(oversized_weight) and row["weight"] >= oversized_weight:
        tags.append("oversized_position")
    if spec.max_runup_20d > 0 and _fin(row["runup_20d"]) and row["runup_20d"] >= RUNUP_NEAR_CAP_SHARE * spec.max_runup_20d:
        tags.append("entry_runup_near_cap")
    if _fin(row["regime_multiplier"]) and row["regime_multiplier"] < LOW_REGIME_MULTIPLIER:
        tags.append("entry_low_regime_multiplier")
    if row["reentry_after_stop"]:
        tags.append("entry_reentry_after_stop")
    if row.get("split_ratio_moves", 0) > 0:
        tags.append("possible_split_ratio_move")
    if not tags:
        tags.append("ordinary_within_stop_budget")
    return tags


def attribute_worst_trades(ledger: pd.DataFrame, spec: prr.VariantSpec,
                           tail_quantile: float = DEFAULT_TAIL_QUANTILE) -> Dict[str, Any]:
    """The worst ``tail_quantile`` of trades by ``pnl_pct_equity`` (at least one, losers
    only), each with its tags and primary cause, plus a summary per cause and bucket."""
    if not (0.0 < tail_quantile <= 1.0):
        raise ValueError(f"tail_quantile must be in (0, 1], got {tail_quantile!r}")
    out: Dict[str, Any] = {"n_trades": int(len(ledger)), "tail_quantile": tail_quantile,
                           "worst": [], "by_cause": {}, "by_bucket": {}}
    if ledger.empty:
        return out
    oversized = float(ledger["weight"].quantile(OVERSIZED_WEIGHT_QUANTILE)) if ledger["weight"].notna().any() else float("nan")
    out["oversized_weight_threshold"] = _none_if_nan(oversized)
    n_tail = max(1, int(math.ceil(tail_quantile * len(ledger))))
    losers = ledger[ledger["pnl"] < 0].sort_values(["pnl_pct_equity", "trade_id"])
    worst = losers.head(n_tail)
    total_loss = float(-ledger.loc[ledger["pnl"] < 0, "pnl"].sum())
    total_pnl = float(ledger["pnl"].sum())
    out.update({"n_tail": int(len(worst)), "total_losing_pnl": -total_loss, "total_pnl": total_pnl})
    for _, row in worst.iterrows():
        tags = trade_tags(row, spec, oversized_weight=oversized)
        rec = {k: (v.isoformat()[:10] if isinstance(v, pd.Timestamp) else
                   (bool(v) if isinstance(v, (bool, np.bool_)) else
                    (_none_if_nan(v) if isinstance(v, (float, np.floating)) else
                     (int(v) if isinstance(v, (np.integer,)) else v))))
               for k, v in row.items()}
        rec["tags"] = tags
        rec["primary_cause"] = tags[0]
        rec["bucket"] = CAUSE_BUCKET[tags[0]]
        rec["share_of_all_losses"] = float(-row["pnl"] / total_loss) if total_loss > 0 else None
        out["worst"].append(rec)
    for key, field_ in (("by_cause", "primary_cause"), ("by_bucket", "bucket")):
        agg: Dict[str, Dict[str, Any]] = {}
        for rec in out["worst"]:
            a = agg.setdefault(rec[field_], {"n": 0, "pnl": 0.0, "pnl_pct_equity": 0.0})
            a["n"] += 1
            a["pnl"] += rec["pnl"]
            a["pnl_pct_equity"] += rec["pnl_pct_equity"] or 0.0
        for a in agg.values():
            a["share_of_all_losses"] = float(-a["pnl"] / total_loss) if total_loss > 0 else None
        out[key] = dict(sorted(agg.items(), key=lambda kv: kv[1]["pnl"]))
    tail_loss = float(-worst["pnl"].sum())
    out["tail_share_of_all_losses"] = tail_loss / total_loss if total_loss > 0 else None
    out["pnl_without_tail"] = total_pnl + tail_loss
    return out


def position_daily_pnl(ledger: pd.DataFrame, market: prr.ReplayMarket, sim: prr.SimResult) -> pd.DataFrame:
    """Dates x trade_id dollar P&L, as the simulator marks it: fill day = shares x
    (close - entry) - entry fee; then shares x (mark - previous mark); exit day =
    shares x (exit open - previous mark) - exit fee. Summed over trades it equals the
    day's equity change (cash earns nothing in the replay), which
    :func:`attribute_worst_days` checks."""
    dates = pd.DatetimeIndex(market.scores.index)
    out = pd.DataFrame(0.0, index=dates, columns=list(ledger["trade_id"]) if len(ledger) else [])
    if ledger.empty:
        return out
    pos_of = {d: i for i, d in enumerate(dates)}
    C = market.close.reindex(index=dates)
    for _, t in ledger.iterrows():
        ei, xi = pos_of[t["entry_date"]], pos_of[t["exit_date"]]
        is_open = t["exit_reason"] == "open_at_end"
        last_mark = xi if is_open else xi - 1
        sh, entry = float(t["shares"]), float(t["entry_price"])
        c = C[t["symbol"]].to_numpy(dtype=float)
        entry_fee, exit_fee = float(t["entry_fee"]), float(t["exit_fee"])
        prev = entry
        col = out[t["trade_id"]].to_numpy(dtype=float).copy()
        for i in range(ei, last_mark + 1):
            px = c[i] if _fin(c[i]) and c[i] > 0 else prev
            col[i] += sh * (px - prev) - (entry_fee if i == ei else 0.0)
            prev = px
        if not is_open:
            col[xi] += sh * (float(t["exit_price"]) - prev) - exit_fee
        out[t["trade_id"]] = col
    return out


def attribute_worst_days(ledger: pd.DataFrame, market: prr.ReplayMarket, sim: prr.SimResult,
                         spec: prr.VariantSpec, *, day_quantile: float = DEFAULT_DAY_QUANTILE,
                         trade_causes: Optional[Mapping[int, str]] = None) -> Dict[str, Any]:
    """The worst ``day_quantile`` of daily returns (at least one negative day), each
    with its top contributing trades and the reconciliation residual (the simulator's
    return minus the sum of reconstructed contributions; float noise only, since the
    simulator records each trade's entry and exit fee)."""
    r = sim.returns.astype(float)
    pnl = position_daily_pnl(ledger, market, sim)
    eq_prev = sim.daily["equity"].shift(1)
    contrib = pnl.div(eq_prev, axis=0)
    oversized = (float(ledger["weight"].quantile(OVERSIZED_WEIGHT_QUANTILE))
                 if len(ledger) and ledger["weight"].notna().any() else float("nan"))
    causes = dict(trade_causes or {})
    for _, row in ledger.iterrows():
        causes.setdefault(int(row["trade_id"]), trade_tags(row, spec, oversized_weight=oversized)[0])
    neg = r[r < 0].sort_values()
    n_tail = max(1, int(math.ceil(day_quantile * len(r)))) if len(neg) else 0
    worst = neg.head(n_tail)
    resid = (r - contrib.sum(axis=1)).iloc[1:] if len(contrib.columns) else r.iloc[1:]
    days: List[Dict[str, Any]] = []
    by_cause: Dict[str, float] = {}
    for d, ret in worst.items():
        row = contrib.loc[d] if len(contrib.columns) else pd.Series(dtype=float)
        row = row[row != 0].sort_values()
        top = []
        for tid, c in row.head(3).items():
            tr = ledger.loc[ledger["trade_id"] == tid].iloc[0]
            top.append({"trade_id": int(tid), "symbol": tr["symbol"], "contribution": float(c),
                        "primary_cause": causes.get(int(tid))})
        for tid, c in row.items():
            if c < 0:
                cause = causes.get(int(tid), "unknown")
                by_cause[cause] = by_cause.get(cause, 0.0) + float(c)
        days.append({"date": str(pd.Timestamp(d).date()), "return": float(ret),
                     "n_positions_contributing": int(len(row)), "top_contributors": top,
                     "residual": float(ret - row.sum())})
    tot = sum(by_cause.values())
    return {
        "day_quantile": day_quantile, "n_days": int(len(r)), "n_tail_days": int(len(worst)),
        "days": days,
        "loss_by_cause": {k: {"sum_contribution": v, "share": (v / tot if tot < 0 else None)}
                          for k, v in sorted(by_cause.items(), key=lambda kv: kv[1])},
        "reconciliation_max_abs_residual": float(resid.abs().max()) if len(resid) else None,
    }


# ---------------------------------------------------------------------------
# Moments: zero inflation and leave-worst-out
# ---------------------------------------------------------------------------

def moment_decomposition(returns: pd.Series, daily: Optional[pd.DataFrame] = None,
                         leave_out: Sequence[int] = (0, 1, 3, 5, 10)) -> Dict[str, Any]:
    """Skew / excess kurtosis on every day vs on active days only (``n_positions`` > 0
    at the previous close, or a non-zero return), the kurtosis zero inflation alone
    would predict (raw active-day kurtosis / active share - 3, valid when the mean is
    small next to the spread), and Sharpe / PSR(0) / skew / kurtosis with the worst k
    days removed (post hoc, labelled)."""
    r = pd.Series(returns).astype(float).fillna(0.0)
    if daily is not None and "n_positions" in daily:
        held = daily["n_positions"].reindex(r.index).shift(1).fillna(0) > 0
        active = held | (r != 0.0)
    else:
        active = r != 0.0
    p = float(active.mean()) if len(r) else float("nan")
    ra = r[active]
    out: Dict[str, Any] = {
        "n_days": int(len(r)), "active_days": int(active.sum()), "active_share": _none_if_nan(p),
        "all_days": {"skew": _none_if_nan(r.skew()) if len(r) > 3 else None,
                     "excess_kurtosis": _none_if_nan(r.kurtosis()) if len(r) > 3 else None},
        "active_days_only": {"skew": _none_if_nan(ra.skew()) if len(ra) > 3 else None,
                             "excess_kurtosis": _none_if_nan(ra.kurtosis()) if len(ra) > 3 else None,
                             "sharpe": series_stats(ra)["sharpe"] if len(ra) > 2 else None},
        "zero_inflation_predicted_excess_kurtosis": None,
        "leave_worst_days_out": [],
        "note": ("A series that is exactly 0.0 on (1 - active_share) of days has raw kurtosis of "
                 "about (active-day raw kurtosis) / active_share. Compare the predicted value with "
                 "the observed all-days kurtosis before reading kurtosis as catastrophic trades."),
    }
    k_a = out["active_days_only"]["excess_kurtosis"]
    if k_a is not None and _fin(p) and p > 0:
        out["zero_inflation_predicted_excess_kurtosis"] = (k_a + 3.0) / p - 3.0
    order = r.sort_values().index
    for k in leave_out:
        if k >= len(r) - 3:
            continue
        rk = r.drop(order[:k]) if k else r
        s = series_stats(rk)
        out["leave_worst_days_out"].append({"k": int(k), "sharpe": s["sharpe"], "psr_0": s["psr_0"],
                                            "skew": s["skew"], "excess_kurtosis": s["excess_kurtosis"]})
    return out


# ---------------------------------------------------------------------------
# Rule sensitivity (one toggle at a time; never a live change)
# ---------------------------------------------------------------------------

@contextlib.contextmanager
def stop_guard_disabled() -> Iterator[None]:
    """Temporarily turn the stop's price-ratio guard off in the REPLAY module only
    (``paper_rules_replay.STOP_MIN_PRICE_RATIO`` / ``STOP_MAX_PRICE_RATIO``), restoring
    both on exit even on error. ``execution.paper_entry_rules`` (the live constant) is
    never touched."""
    lo, hi = prr.STOP_MIN_PRICE_RATIO, prr.STOP_MAX_PRICE_RATIO
    prr.STOP_MIN_PRICE_RATIO, prr.STOP_MAX_PRICE_RATIO = 0.0, float("inf")
    try:
        yield
    finally:
        prr.STOP_MIN_PRICE_RATIO, prr.STOP_MAX_PRICE_RATIO = lo, hi


TOGGLES: Tuple[Tuple[str, str], ...] = (
    ("base", "the configuration as replayed"),
    ("runup_cap_off", "20-day run-up cap off (max_runup_20d = 0)"),
    ("atr_stop_off", "ATR stop and its cooldown off"),
    ("stop_guard_off", "stop fires whatever close / entry is (STOP_MIN/MAX_PRICE_RATIO guard off)"),
    ("cooldown_off", "5-day re-entry cooldown after a stop off"),
    ("entry_cap_off", "3 new entries per day cap off"),
    ("sector_cap_off", "2 positions per sector cap off"),
    ("regime_none", "regime input replaced by NONE's (multiplier 1.0, rules-only kill switch)"),
    # S2's arms (docs/experiments/s2_atr_stop.md): the stop multiple only.
    ("atr_stop_2_0", "S2 arm B: 2.0x ATR stop (control 2.5x)"),
    ("atr_stop_3_5", "S2 arm C: 3.5x ATR stop"),
    # S3's regime handling (docs/experiments/s3_entry_rules.md). Approximations: the
    # floor applies to a measured multiplier only (a missing reading still sizes 0, as
    # the replay fails closed), and "vetoes off" clears both the HMM block and the
    # macro kill switch.
    ("regime_floor", "regime multiplier floored at HMM_BEAR_MIN_SIZE_MULTIPLIER (shipped default)"),
    ("regime_vetoes_off", "regime block and macro kill switch off (PAPER_PIPELINE_SKIP_REGIME_GATES-like)"),
    ("live_2026_11_25", "approx. live paper since 2026-11-25 (S3 amendment 8): no daily / sector / "
                        "run-up cap, no cooldown, 2.5x stop, regime floor, regime vetoes off"),
)
NOT_REPLAYABLE: Tuple[Tuple[str, str], ...] = (
    ("earnings_blackout", "5-day earnings blackout: no point-in-time earnings source; not replayed"),
    ("time_stop", "no time stop exists in the replayed rules; holding_sessions is reported instead"),
    ("probe_weight", "PAPER_PIPELINE_PROBE_WEIGHT cold-start sizing: not replayed"),
)


def shipped_regime_floor() -> float:
    """``HMM_BEAR_MIN_SIZE_MULTIPLIER``'s shipped field default (not this machine's
    ``.env``), so every machine replays the same floor."""
    try:
        from settings import Settings

        return float(Settings.model_fields["HMM_BEAR_MIN_SIZE_MULTIPLIER"].default)
    except Exception:  # noqa: BLE001 -- documented fallback, disclosed in the table
        return 0.25


def _floored(regime: prr.RegimeInputs, floor: float) -> prr.RegimeInputs:
    m = regime.multiplier.astype(float)
    return replace(regime, multiplier=m.where(m.isna(), m.clip(lower=floor)))


def _no_vetoes(regime: prr.RegimeInputs) -> prr.RegimeInputs:
    return replace(regime, block=pd.Series(False, index=regime.block.index),
                   kill=pd.Series(False, index=regime.kill.index))


def _run_toggle(name: str, market: prr.ReplayMarket, regimes: Mapping[str, prr.RegimeInputs],
                spec: prr.VariantSpec, base_key: str, sim_kwargs: Mapping[str, Any]) -> prr.SimResult:
    regime = regimes[base_key]
    s = spec
    if name == "atr_stop_2_0":
        s = replace(spec, atr_stop_multiple=2.0)
    elif name == "atr_stop_3_5":
        s = replace(spec, atr_stop_multiple=3.5)
    elif name == "regime_floor":
        regime = _floored(regime, shipped_regime_floor())
    elif name == "regime_vetoes_off":
        regime = _no_vetoes(regime)
    elif name == "live_2026_11_25":
        s = replace(spec, entry_cap=0, sector_cap=0, max_runup_20d=0.0, cooldown_days=0,
                    atr_stop_multiple=prr.ATR_STOP_MULTIPLE)
        regime = _no_vetoes(_floored(regime, shipped_regime_floor()))
    if name == "runup_cap_off":
        s = replace(spec, max_runup_20d=0.0)
    elif name == "atr_stop_off":
        s = replace(spec, atr_stop_multiple=0.0, cooldown_days=0)
    elif name == "cooldown_off":
        s = replace(spec, cooldown_days=0)
    elif name == "entry_cap_off":
        s = replace(spec, entry_cap=0)
    elif name == "sector_cap_off":
        s = replace(spec, sector_cap=0)
    elif name == "regime_none":
        regime = regimes["NONE"]
    if name == "stop_guard_off":
        with stop_guard_disabled():
            return prr.simulate_paper_rules(market, regime, s, **sim_kwargs)
    return prr.simulate_paper_rules(market, regime, s, **sim_kwargs)


def _sim_row(sim: prr.SimResult, *, n_trials: int, sr_variance: Optional[float]) -> Dict[str, Any]:
    st = series_stats(sim.returns, n_trials=n_trials, sr_variance=sr_variance)
    tr = prr.trading_diagnostics(sim)
    act = prr.active_span_metrics(sim.returns)
    pnl = [t["pnl"] for t in sim.trades]
    eq0 = float(sim.daily["equity"].iloc[0]) if len(sim.daily) else float("nan")
    return {**st, "entries": tr["entries_total"], "closed_trades": tr["closed_trades"],
            "open_at_end": len(sim.open_at_end), "exposure_pct_mean": tr["exposure_pct_mean"],
            "active_share": act["active_share"],
            "worst_closed_trade_pct_start_equity": (float(min(pnl)) / eq0 if pnl and _fin(eq0) else None),
            "stop_exits": sim.counters.get("exits_stop_atr"),
            "stop_skipped_price_ratio_days": sim.counters.get("stop_skipped_price_ratio"),
            # The guard skips where the stop would have fired (disclosure; positions held).
            "stop_guard_blocked_positions": sim.counters.get("stop_guard_blocked_positions")}


def rule_sensitivity(market: prr.ReplayMarket, regimes: Mapping[str, prr.RegimeInputs],
                     sim_kwargs: Mapping[str, Any], *, base_key: str = "V3X",
                     reference_sims: Optional[Mapping[str, prr.SimResult]] = None,
                     n_trials: int = prr.EFFECTIVE_TRIALS,
                     sr_variance: Optional[float] = None,
                     toggles: Sequence[str] = tuple(t for t, _ in TOGGLES)) -> Dict[str, Any]:
    """One row per toggle (see ``TOGGLES``) on ``base_key``'s spec and regime, plus each
    reference sim as-is, plus the rules that cannot be replayed. ``delta_sharpe`` is
    against the base row. In-sample: see ``DIAGNOSTIC_LABEL``."""
    spec = prr.VARIANTS[base_key]
    desc = dict(TOGGLES)
    rows: List[Dict[str, Any]] = []
    for name in toggles:
        if name == "regime_none" and "NONE" not in regimes:
            rows.append({"toggle": name, "description": desc[name], "error": "no NONE regime inputs"})
            continue
        sim = _run_toggle(name, market, regimes, spec, base_key, sim_kwargs)
        rows.append({"toggle": name, "description": desc[name],
                     **_sim_row(sim, n_trials=n_trials, sr_variance=sr_variance)})
    for key, sim in (reference_sims or {}).items():
        rows.append({"toggle": f"reference:{key}", "description": prr.VARIANTS[key].description,
                     **_sim_row(sim, n_trials=n_trials, sr_variance=sr_variance)})
    base = next((r for r in rows if r["toggle"] == "base"), None)
    for r in rows:
        b, v = (base or {}).get("sharpe"), r.get("sharpe")
        r["delta_sharpe"] = (v - b) if _fin(b) and _fin(v) else None
    for name, why in NOT_REPLAYABLE:
        rows.append({"toggle": name, "description": why, "not_replayable": True})
    return {"base": base_key, "n_trials": int(n_trials), "sr_variance": sr_variance,
            "regime_floor": shipped_regime_floor(), "label": DIAGNOSTIC_LABEL, "rows": rows}


# ---------------------------------------------------------------------------
# End-to-end
# ---------------------------------------------------------------------------

def attribute_variant(sim: prr.SimResult, market: prr.ReplayMarket, regime: prr.RegimeInputs,
                      spec: prr.VariantSpec, *, tail_quantile: float = DEFAULT_TAIL_QUANTILE,
                      day_quantile: float = DEFAULT_DAY_QUANTILE) -> Dict[str, Any]:
    ledger = trade_ledger(sim, market, regime, spec)
    trades = attribute_worst_trades(ledger, spec, tail_quantile=tail_quantile)
    causes = {int(w["trade_id"]): w["primary_cause"] for w in trades["worst"]}
    days = attribute_worst_days(ledger, market, sim, spec, day_quantile=day_quantile, trade_causes=causes)
    return {"variant": spec.key, "strategy_id": spec.strategy_id, "description": spec.description,
            "stats": series_stats(sim.returns), "moments": moment_decomposition(sim.returns, sim.daily),
            "worst_trades": trades, "worst_days": days, "counters": dict(sim.counters)}


def run_attribution(bundle: Mapping[str, Any], *, base_key: str = "V3X", reference_key: Optional[str] = None,
                    tail_quantile: float = DEFAULT_TAIL_QUANTILE, day_quantile: float = DEFAULT_DAY_QUANTILE,
                    data_source: str = "unknown") -> Dict[str, Any]:
    """Attribution for ``base_key`` and the reference (passing) variant, plus the rule
    sensitivity table, from a bundle with ``sims``, ``market``, ``regimes`` and
    ``sim_kwargs`` (``scripts/refresh_validations.py::_compute_paper_rules_family`` or
    :func:`synthetic_bundle`). ``reference_key`` None = the family's harness-selected
    variant (full-sample Sharpe argmax), else NONE."""
    sims = bundle["sims"]
    market, regimes, sim_kwargs = bundle["market"], bundle["regimes"], bundle["sim_kwargs"]
    if base_key not in sims:
        raise KeyError(f"variant {base_key!r} was not simulated (errors: {bundle.get('errors')})")
    selection = prr.family_selection_and_dsr({k: s.returns for k, s in sims.items()})
    if reference_key is None:
        reference_key = selection.get("harness_selected_variant") or "NONE"
        if reference_key == base_key:
            reference_key = "NONE" if "NONE" in sims and base_key != "NONE" else reference_key
    var = selection.get("sharpe_variance_across_variants")
    out: Dict[str, Any] = {
        "label": DIAGNOSTIC_LABEL, "data_source": data_source,
        "replay_span": [str(sims[base_key].returns.index[0].date()), str(sims[base_key].returns.index[-1].date())],
        "variants_simulated": sorted(sims),
        "family_selection": {"harness_selected_variant": selection.get("harness_selected_variant"),
                             "sharpe_variance_across_variants": var,
                             "effective_trials": selection.get("effective_trials"),
                             "per_variant": selection.get("per_variant")},
        "family_diagnostics_pit_hmm": (bundle.get("family_diagnostics") or {}).get("pit_hmm"),
        "base": attribute_variant(sims[base_key], market, regimes[base_key], prr.VARIANTS[base_key],
                                  tail_quantile=tail_quantile, day_quantile=day_quantile),
    }
    if reference_key in sims:
        out["reference"] = attribute_variant(sims[reference_key], market, regimes[reference_key],
                                             prr.VARIANTS[reference_key], tail_quantile=tail_quantile,
                                             day_quantile=day_quantile)
    out["sensitivity"] = rule_sensitivity(
        market, regimes, sim_kwargs, base_key=base_key,
        reference_sims={reference_key: sims[reference_key]} if reference_key in sims else None,
        n_trials=int(selection.get("effective_trials") or prr.EFFECTIVE_TRIALS), sr_variance=var)
    return out


# ---------------------------------------------------------------------------
# Synthetic fixture (offline demo and tests; labelled synthetic everywhere)
# ---------------------------------------------------------------------------

SYNTHETIC_SIM_KWARGS = dict(vol_target=0.10, max_leverage=1.0, max_position_weight=0.15,
                            max_portfolio_gross=1.0, starting_equity=100_000.0,
                            max_portfolio_heat=None, daily_loss_limit_pct=None)


def synthetic_bundle(seed: int = 7, n_days: int = 1000, n_tickers: int = 10,
                     reading_share: float = 0.25, plant: bool = True,
                     cost_model: Any = None) -> Dict[str, Any]:
    """A seeded synthetic replay: GBM closes, persistent random scores, four sectors,
    and two regime inputs. ``V3X``-like: a regime multiplier that is NaN (no reading,
    size 0, as the PIT HMM before its first reading) for the first
    ``1 - reading_share`` of days and ~0.8 afterwards. ``NONE``: multiplier 1.0.

    ``plant=True`` adds two catastrophic trades inside the active span:
    * ``CRSH`` (planted catastrophe): BUY on a flat, low-vol name, then an overnight
      gap to 0.45 x the prior close and a further 1%/session slide for 30 sessions with
      a HOLD score, so close / entry < 0.5 and the stop's price-ratio guard skips the
      stop the whole way down; RISK REDUCE 30 sessions after the gap;
    * ``GAPD``: BUY, then an overnight gap of -20% straight through the stop (inside
      the guard), stop exit at the next open.
    Not market data: the numbers say nothing about any real strategy."""
    rng = np.random.RandomState(seed)
    idx = pd.bdate_range("2019-01-02", periods=n_days)
    names = [f"S{i:02d}" for i in range(n_tickers)]
    tick = names + (["CRSH", "GAPD"] if plant else [])
    close = pd.DataFrame(index=idx, columns=tick, dtype=float)
    score = pd.DataFrame(index=idx, columns=tick, dtype=float)
    for t in names:
        close[t] = 100.0 * np.exp(np.cumsum(rng.normal(0.0003, 0.015, n_days)))
        z = np.zeros(n_days)
        for i in range(1, n_days):
            z[i] = 0.92 * z[i - 1] + rng.normal(0, 3.0)
        score[t] = 50.0 + z
    start_active = int(round(n_days * (1.0 - reading_share)))
    vol = pd.DataFrame(0.25, index=idx, columns=tick)
    if plant:
        for t in ("CRSH", "GAPD"):
            close[t] = 100.0 * np.exp(np.cumsum(rng.normal(0.0, 0.002, n_days)))
            score[t] = 45.0
            vol[t] = 0.08  # low vol -> large vol-target weight (capped at max_position_weight)
        d0 = start_active + 20
        score.iloc[d0, tick.index("CRSH")] = 60.0           # decision at close d0, fill at open d0+1
        crash = d0 + 3
        c = close["CRSH"].to_numpy().copy()
        c[crash:] = c[crash:] * 0.45
        slide = np.minimum(np.arange(n_days - crash), 30)
        c[crash:] = c[crash:] * (0.99 ** slide)               # keeps sliding ~26% after the gap
        close["CRSH"] = c
        score.iloc[crash + 30, tick.index("CRSH")] = 30.0    # RISK REDUCE 30 sessions later
        g0 = start_active + 60
        score.iloc[g0, tick.index("GAPD")] = 60.0
        gap = g0 + 4
        c = close["GAPD"].to_numpy().copy()
        c[gap:] = c[gap:] * 0.80
        close["GAPD"] = c
    opens = close.shift(1) * (1.0 + pd.DataFrame(rng.normal(0, 0.002, (n_days, len(tick))), index=idx, columns=tick))
    opens.iloc[0] = close.iloc[0]
    if plant:
        # The gap happens at the open: the crash / gap day's open already sits at the new level.
        opens.iloc[crash, tick.index("CRSH")] = close.iloc[crash, tick.index("CRSH")]
        opens.iloc[gap, tick.index("GAPD")] = close.iloc[gap, tick.index("GAPD")]
    atr = close.diff().abs().rolling(14, min_periods=14).mean()
    sectors = {t: ["Tech", "Health", "Energy", "Financials"][i % 4] for i, t in enumerate(tick)}
    market = prr.ReplayMarket(scores=score, open=opens, close=close, vol=vol, atr=atr, sectors=sectors)
    mult = pd.Series(np.nan, index=idx)
    mult.iloc[start_active:] = np.clip(0.8 + rng.normal(0, 0.05, n_days - start_active), 0.5, 1.0)
    regimes = {
        "V3X": prr.RegimeInputs(multiplier=mult, block=pd.Series(False, index=idx),
                                kill=pd.Series(False, index=idx)),
        "NONE": prr.RegimeInputs(multiplier=pd.Series(1.0, index=idx), block=pd.Series(False, index=idx),
                                 kill=pd.Series(False, index=idx)),
    }
    kw = dict(SYNTHETIC_SIM_KWARGS)
    if cost_model is not None:
        kw["cost_model"] = cost_model
    sims = {k: prr.simulate_paper_rules(market, regimes[k], prr.VARIANTS[k], **kw) for k in regimes}
    return {"sims": sims, "market": market, "regimes": regimes, "sim_kwargs": kw, "errors": {},
            "synthetic": {"seed": seed, "n_days": n_days, "reading_share": reading_share,
                          "first_active_index": start_active, "planted": ["CRSH", "GAPD"] if plant else []}}


def fmp_bundle(start: str, end: Optional[str]) -> Dict[str, Any]:
    """The 2026-11-21 fix-log entry's data path: FMP bars for PAPER_RULES_UNIVERSE and
    ``_compute_paper_rules_family`` (score panel + PIT HMM from the macro store)."""
    import scripts.refresh_validations as rv

    end = end or pd.Timestamp.today().strftime("%Y-%m-%d")
    closes = rv._download_closes(rv._spy_plus_capped_universe(), start, end)
    # lag_sensitivity=False: the FRED-lag check is two more full HMM ensemble
    # walk-forwards whose result this tool never reads (it uses market, regimes
    # and sim_kwargs only). Variants and regimes are identical either way.
    bundle = rv._compute_paper_rules_family(closes, cache=True, lag_sensitivity=False)
    if bundle is None:
        raise RuntimeError("the window is too short for the score panel (needs > 504 rows)")
    for k in ("market", "regimes", "sim_kwargs"):
        if k not in bundle:
            raise RuntimeError(f"_compute_paper_rules_family did not return {k!r}; update the checkout")
    bundle = dict(bundle)
    bundle["universe_coverage"] = {"requested": len(rv._spy_plus_capped_universe()),
                                   "downloaded": int(closes.shape[1])}
    return bundle


# ---------------------------------------------------------------------------
# Rendering + CLI
# ---------------------------------------------------------------------------

def _fmt(x: Any, pct: bool = False, nd: int = 3) -> str:
    if x is None or (isinstance(x, float) and not math.isfinite(x)):
        return "n/a"
    if isinstance(x, (bool, np.bool_)):
        return "yes" if x else "no"
    if isinstance(x, (int, np.integer)):
        return str(int(x))
    if isinstance(x, (float, np.floating)):
        return f"{x * 100:.{max(nd - 2, 1)}f}%" if pct else f"{x:.{nd}f}"
    return str(x)


def render_markdown(result: Mapping[str, Any]) -> str:
    L: List[str] = []
    L.append(f"# Paper-rules left-tail attribution ({result['data_source']})\n")
    L.append(f"> {result['label']}\n")
    L.append(f"Replay span {result['replay_span'][0]}..{result['replay_span'][1]}; variants simulated: "
             f"{', '.join(result['variants_simulated'])}; harness-selected (full-sample argmax): "
             f"{result['family_selection']['harness_selected_variant']}.\n")
    for role in ("base", "reference"):
        v = result.get(role)
        if not v:
            continue
        s, m = v["stats"], v["moments"]
        L.append(f"## {role}: {v['variant']} (`{v['strategy_id']}`)\n")
        L.append("| Sharpe | PSR(0) | skew | excess kurtosis | MaxDD | total return | active share |")
        L.append("|---|---|---|---|---|---|---|")
        L.append(f"| {_fmt(s['sharpe'])} | {_fmt(s['psr_0'])} | {_fmt(s['skew'], nd=2)} | "
                 f"{_fmt(s['excess_kurtosis'], nd=1)} | {_fmt(s['max_drawdown'], True)} | "
                 f"{_fmt(s['total_return'], True)} | {_fmt(m['active_share'], True)} |\n")
        L.append(f"Moments on active days only: skew {_fmt(m['active_days_only']['skew'], nd=2)}, excess "
                 f"kurtosis {_fmt(m['active_days_only']['excess_kurtosis'], nd=1)}; zero inflation alone "
                 f"predicts all-days excess kurtosis {_fmt(m['zero_inflation_predicted_excess_kurtosis'], nd=1)} "
                 f"(observed {_fmt(m['all_days']['excess_kurtosis'], nd=1)}).\n")
        L.append("Leave worst k days out (post hoc):\n")
        L.append("| k | Sharpe | PSR(0) | skew | excess kurtosis |")
        L.append("|---|---|---|---|---|")
        for row in m["leave_worst_days_out"]:
            L.append(f"| {row['k']} | {_fmt(row['sharpe'])} | {_fmt(row['psr_0'])} | {_fmt(row['skew'], nd=2)} | "
                     f"{_fmt(row['excess_kurtosis'], nd=1)} |")
        wt = v["worst_trades"]
        L.append(f"\nWorst {wt.get('n_tail', 0)} of {wt['n_trades']} trades (q = {wt['tail_quantile']}); "
                 f"share of all losing P&L: {_fmt(wt.get('tail_share_of_all_losses'), True)}.\n")
        L.append("| symbol | entry | exit | exit reason | return | P&L % equity | weight | run-up | regime mult | "
                 "guard-blocked stop days | worst gap | primary cause | bucket | tags |")
        L.append("|---|---|---|---|---|---|---|---|---|---|---|---|---|---|")
        for w in wt["worst"]:
            L.append(f"| {w['symbol']} | {w['entry_date']} | {w['exit_date']} | {w['exit_reason']} | "
                     f"{_fmt(w['return_pct'], True)} | {_fmt(w['pnl_pct_equity'], True, 4)} | {_fmt(w['weight'], True)} | "
                     f"{_fmt(w['runup_20d'], True)} | {_fmt(w['regime_multiplier'], nd=2)} | "
                     f"{w['guard_blocked_stop_days']} | {_fmt(w['worst_overnight_gap'], True)} | "
                     f"{w['primary_cause']} | {w['bucket']} | {', '.join(w['tags'])} |")
        wd = v["worst_days"]
        L.append(f"\nWorst {wd['n_tail_days']} days (q = {wd['day_quantile']}), loss by primary cause of the "
                 f"contributing trade (reconciliation max |residual| "
                 f"{_fmt(wd['reconciliation_max_abs_residual'], nd=6)}):\n")
        L.append("| cause | sum of contributions | share |")
        L.append("|---|---|---|")
        for cause, a in wd["loss_by_cause"].items():
            L.append(f"| {cause} | {_fmt(a['sum_contribution'], True, 4)} | {_fmt(a['share'], True)} |")
        L.append("")
    sens = result["sensitivity"]
    L.append(f"## Rule sensitivity on {sens['base']} (one toggle at a time)\n")
    L.append(f"> {sens['label']} DSR deflated for {sens['n_trials']} trials with the cross-variant Sharpe "
             f"variance {_fmt(sens['sr_variance'], nd=5)} of the {len(result['variants_simulated'])} simulated "
             f"variants.\n")
    L.append("| toggle | Sharpe | Δ Sharpe | PSR(0) | DSR(family) | skew | excess kurtosis | MaxDD | entries | "
             "stop exits | guard-skipped stop days |")
    L.append("|---|---|---|---|---|---|---|---|---|---|---|")
    for r in sens["rows"]:
        if r.get("not_replayable"):
            L.append(f"| {r['toggle']} | not replayable | | | | | | | | | |")
            continue
        if "error" in r:
            L.append(f"| {r['toggle']} | error: {r['error']} | | | | | | | | | |")
            continue
        L.append(f"| {r['toggle']} | {_fmt(r['sharpe'])} | {_fmt(r['delta_sharpe'])} | {_fmt(r['psr_0'])} | "
                 f"{_fmt(r['dsr_family'])} | {_fmt(r['skew'], nd=2)} | {_fmt(r['excess_kurtosis'], nd=1)} | "
                 f"{_fmt(r['max_drawdown'], True)} | {_fmt(r['entries'])} | {_fmt(r['stop_exits'])} | "
                 f"{_fmt(r['stop_skipped_price_ratio_days'])} |")
    L.append("")
    for name, why in NOT_REPLAYABLE:
        L.append(f"- `{name}`: {why}")
    return "\n".join(L) + "\n"


def _json_default(o: Any) -> Any:
    if isinstance(o, pd.Timestamp):
        return o.isoformat()
    if isinstance(o, (np.integer,)):
        return int(o)
    if isinstance(o, (np.floating,)):
        return float(o) if math.isfinite(float(o)) else None
    if isinstance(o, (np.bool_,)):
        return bool(o)
    return str(o)


def _json_safe(x: Any) -> Any:
    if isinstance(x, dict):
        return {str(k): _json_safe(v) for k, v in x.items()}
    if isinstance(x, (list, tuple)):
        return [_json_safe(v) for v in x]
    if isinstance(x, float) and not math.isfinite(x):
        return None
    return x


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="python -m validation.paper_rules_tail_attribution",
        description=("Read-only, in-sample left-tail attribution for the paper-rules replay "
                     "(backlog F4): which rules the worst trades and days come from, and a "
                     "one-toggle-at-a-time sensitivity table. Changes no live rule or setting."),
        epilog=("--source fmp needs FMP_API_KEY, the network and the local macro store (run it on the "
                "operator's machine); --source synthetic is an offline demo whose numbers say nothing "
                "about any real strategy."),
    )
    p.add_argument("--source", choices=("synthetic", "fmp"), default="synthetic",
                   help="synthetic (offline, seeded) or fmp (the fix-log entry's data path). Default synthetic.")
    p.add_argument("--start", default="2005-01-01", help="fmp: backtest start (default 2005-01-01, as the fix log).")
    p.add_argument("--end", default=None, help="fmp: backtest end (default today).")
    p.add_argument("--variant", default="V3X", choices=sorted(prr.VARIANTS), help="variant to attribute (default V3X).")
    p.add_argument("--reference", default=None, choices=sorted(prr.VARIANTS),
                   help="reference variant (default: the family's harness-selected variant, else NONE).")
    p.add_argument("--tail-quantile", type=float, default=DEFAULT_TAIL_QUANTILE,
                   help=f"share of worst trades to attribute (default {DEFAULT_TAIL_QUANTILE}).")
    p.add_argument("--day-quantile", type=float, default=DEFAULT_DAY_QUANTILE,
                   help=f"share of worst days to attribute (default {DEFAULT_DAY_QUANTILE}).")
    p.add_argument("--seed", type=int, default=7, help="synthetic: RNG seed (default 7).")
    p.add_argument("--out-dir", default="reports/tail_attribution",
                   help="where to write <source>_<variant>_tail_attribution.{json,md} (default reports/tail_attribution).")
    p.add_argument("--json", action="store_true", help="also print the JSON result on stdout (last line).")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    if args.source == "fmp":
        # Progress: the PIT HMM ensemble logs one line per member at INFO (each is a
        # minutes-long walk-forward). basicConfig is a no-op if logging is already set up.
        logging.basicConfig(level=logging.WARNING, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
        logging.getLogger("validation.pit_hmm_regime").setLevel(logging.INFO)
        try:
            from scripts._bootstrap import bootstrap
            bootstrap()
        except Exception as exc:  # noqa: BLE001 -- environment setup must not crash the tool
            print(f"warning: bootstrap failed ({exc}); continuing", file=sys.stderr)
        try:
            bundle = fmp_bundle(args.start, args.end)
        except Exception as exc:  # noqa: BLE001 -- honest, non-zero exit
            print(f"error: could not build the FMP replay: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 2
        source = f"fmp ({args.start}..{args.end or 'today'}, PAPER_RULES_UNIVERSE)"
    else:
        if args.variant not in ("V3X", "NONE"):
            print("error: --source synthetic only builds V3X and NONE", file=sys.stderr)
            return 2
        bundle = synthetic_bundle(seed=args.seed)
        source = f"SYNTHETIC (seed {args.seed}; planted trades {bundle['synthetic']['planted']})"
    result = run_attribution(bundle, base_key=args.variant, reference_key=args.reference,
                             tail_quantile=args.tail_quantile, day_quantile=args.day_quantile,
                             data_source=source)
    if "universe_coverage" in bundle:
        result["universe_coverage"] = bundle["universe_coverage"]
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    stem = f"{args.source}_{args.variant}_tail_attribution"
    payload = json.dumps(_json_safe(result), default=_json_default, indent=2)
    (out / f"{stem}.json").write_text(payload)
    md = render_markdown(result)
    (out / f"{stem}.md").write_text(md)
    print(md)
    print(f"wrote {out / (stem + '.json')} and {out / (stem + '.md')}", file=sys.stderr)
    if args.json:
        print(json.dumps(_json_safe(result), default=_json_default))
    return 0


if __name__ == "__main__":
    sys.exit(main())
