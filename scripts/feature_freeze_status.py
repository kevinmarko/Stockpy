"""
scripts/feature_freeze_status.py
================================
Read-only progress report for the step 7 feature freeze (see CLAUDE.md's
"Feature freeze" section).

The freeze ends when the pipeline has closed enough of its OWN paper trades
to measure it: ``paper_closed_trades`` rows with
``strategy_id == main_orchestrator.PIPELINE_STRATEGY_ID`` ("main_pipeline").
Manual Quick Trade, delta-hedge and untagged rows never count.

A "quality" block (hold times, close reasons, entry clumping, open P&L, sector
concentration, and ``entry_runup``: entry score, 20d/60d pre-entry run-up from
``price_bars`` closes strictly before the entry date, result, correlations,
score>=90 split, entry clustering and exit mix; see
docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md, and
``independence``: trades per ET entry session, the mean trade return and the
bootstrap Kelly 5th percentile with trade-resampled vs session-resampled 95%
intervals, the analytic design effect and effective n with 95% intervals (None
below 10 sessions; effective n never above n and an upper bound) -- see
``validation/cluster_bootstrap.py``) is reported alongside but never affects the gate or exit code.
Open positions are marked from stored ``price_bars`` closes (no network);
``--live-quotes`` opts in to live quotes. Unmeasurable values are None.

Realized P&L is gross of ENTRY costs for every trade entered before
``ENTRY_FEES_RECORDED_SINCE`` (#1194, 2026-11-18): the paper ledger only began
charging entry commission + fees into realized P&L then, and no record of the
older entry costs exists (``paper_orders`` has no commission column), so they
are disclosed (``entry_costs_unrecorded``, ``entry_costs_unrecorded_open``,
``pnl_basis``), never estimated into the total.

``kelly_pace`` (``sizing/kelly_pace.py``, backlog F5) reports how fast the
production Kelly sample is filling: qualifying closes per week over a trailing
window, ``sizing.kelly.MIN_TRADES_REQUIRED``, the trades still needed and a
straight-line projected date, or ``unavailable`` with a reason (pace 0, too
few weeks of data). It reads the transactions ``trades`` ledger Kelly reads,
not the paper ledger this gate counts, and never changes the gate.

Exit codes: 0 = the minimum (``--min``, default 30) is reached; 2 = still
frozen. It never writes anything.

Scoring cutovers (dated; the count and ``EXCLUDED_TRADES`` are NOT changed by
them -- compare outcomes before/after by ``entry_ts``):

* 2026-11-17 -- scoring parity and honest inputs (plan
  ``.claude/scoring_parity_and_input_defaults_implementation_plan.md``,
  Phases 1-2): ``main_pipeline`` paper decisions changed (missing technicals
  score 0 instead of bearish readings, the "HOLD (insufficient data)"
  coverage floor, missing fundamentals are unknown instead of Graham -5,
  portfolio heat from the real paper book, no probe-size buy on unmeasured
  vol). Trades entered before and after this date come from different
  scoring models. ``docs/RUNBOOK.md`` section 3.16,
  ``docs/known_issues/scoring_path_divergence_live_queue_2026_11.md``.
"""
from __future__ import annotations

import argparse
import json
import logging
import statistics
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Optional
from zoneinfo import ZoneInfo

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

PIPELINE_STRATEGY_ID = "main_pipeline"  # == main_orchestrator.PIPELINE_STRATEGY_ID
FREEZE_MIN_TRADES = 30
FREEZE_TARGET_TRADES = 50

# Pipeline-tagged trades the operator ruled out of the freeze count. The one
# table lives in execution/model_trade_policy.py so Kelly, the scoring Edge
# Ratio and the ML features exclude exactly the same trades.
from execution.model_trade_policy import EXCLUDED_TRADES  # noqa: E402

# When the paper ledger started recording entry commission + fees
# (paper_positions.entry_fees, prorated into realized_pnl at close): the merge
# of #1194. A position opened before it has entry_fees 0.0 (never recorded),
# so its close is net of the exit cost only. Honest limitation: a position
# opened between this merge and the daemon's next restart would also lack
# them but is not flagged; no pipeline entry happened in that window
# (entries 2026-11-02, then none until after 2026-11-19).
ENTRY_FEES_RECORDED_SINCE = datetime(2026, 11, 18, 20, 5, 39, tzinfo=timezone.utc)

_ET = ZoneInfo("America/New_York")
_STALE_MARK_DAYS = 4  # shown, never hidden: an older mark is flagged in the text output
_LOW_SAMPLE_N = 10
_UNAVAILABLE = "unavailable"
DEFAULT_INDEPENDENCE_BOOTSTRAPS = 10_000  # resamples for the "independence" block (--bootstraps)

logger = logging.getLogger(__name__)


def _exclusion_reason(trade: Dict[str, Any]) -> Optional[str]:
    """The row's ``EXCLUDED_TRADES`` reason, else its unresolved
    unverified-close reason (``unverified_reason``, attached by
    ``PaperAccountStore.get_full_closed_trades`` from
    ``paper_trade_exclusions``: a late split the replay could not match),
    else None."""
    symbol = str(trade.get("symbol") or "").upper()
    entry = _parse_ts(trade.get("entry_ts"))
    for (trade_id, ex_symbol, ex_entry), reason in EXCLUDED_TRADES.items():
        if (trade.get("trade_id") == trade_id and symbol == ex_symbol
                and entry is not None and entry == _parse_ts(ex_entry)):
            return reason
    from execution.model_trade_policy import unverified_reason

    return unverified_reason(trade)


#: Printed when the unverified-close markers could not be read: the count is
#: disclosed as possibly including unverified closes, never silently.
EXCLUSIONS_UNREADABLE_NOTE = ("Unverified-close markers (paper_trade_exclusions) could not be "
                              "read: the count may include closes that should be excluded.")


def _pipeline_closed_rows(closed: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """main_pipeline's closed rows that can count: never an option contract,
    the same rule Kelly's sample uses (``execution/model_trade_policy.py``,
    ``filter_model_trades``). main_pipeline books equities only today, so
    this drops nothing live; it keeps the two counts from ever disagreeing
    (2026-11-26, .claude/paper_track_record_integrity_2026_11_findings.md)."""
    from execution.model_trade_policy import _is_option_symbol

    return [t for t in closed
            if t.get("strategy_id") == PIPELINE_STRATEGY_ID and not _is_option_symbol(t.get("symbol"))]


def pipeline_owned(closed: List[Dict[str, Any]]) -> tuple:
    """Split closed trades into (counted pipeline trades, excluded pipeline trades).

    One position round trip counts ONCE: the partial closes of a position
    (same strategy_id, symbol, side, entry_ts -- e.g. an exit the paper
    participation cap spread over several cycles, one ``paper_closed_trades``
    row per cycle) are merged into one trade with summed P&L and qty-weighted
    prices (``execution/model_trade_policy.py::merge_round_trips``), after the
    main_pipeline filter and the exclusion check. A single-row close is
    counted exactly as before.

    Exclusion is per round trip, the same rule Kelly and the probe gate use
    (``execution/model_trade_policy.py::filter_model_trades``): when one close
    of a position is in ``EXCLUDED_TRADES``, every close of that position is
    excluded, so a partial close's P&L is never counted as the round trip."""
    from execution.model_trade_policy import merge_round_trips

    own = _pipeline_closed_rows(closed)
    flagged = _excluded_round_trip_rows(own)
    excluded = [t for i, t in enumerate(own) if i in flagged]
    counted = [t for i, t in enumerate(own) if i not in flagged]
    return merge_round_trips(counted, strategy_key="strategy_id", qty_key="qty"), excluded


def _excluded_round_trip_rows(own: List[Dict[str, Any]]) -> set:
    """Indexes into ``own`` of the rows excluded: their own ``EXCLUDED_TRADES``
    match, or another close of the same position's."""
    flagged = {i for i, t in enumerate(own) if _exclusion_reason(t) is not None}
    if not flagged:
        return flagged
    keys = _merged_round_trip_keys(own)
    hit = {keys[i] for i in flagged if keys[i] is not None}
    return flagged | {i for i, k in enumerate(keys) if k is not None and k in hit}


def _merged_round_trip_keys(own: List[Dict[str, Any]]) -> List[Optional[tuple]]:
    """Per row, its round-trip key when its position is one merge_round_trips
    merges (more than one row, one tagged partial), else None: untagged rows
    sharing a key stay separate trades, excluded one by one."""
    from execution.model_trade_policy import _round_trip_key, is_partial_close

    keys = [_round_trip_key(t, "strategy_id") for t in own]
    count = Counter(k for k in keys if k is not None)
    tagged = {k for k, t in zip(keys, own) if k is not None and is_partial_close(t)}
    return [k if k is not None and k in tagged and count[k] > 1 else None for k in keys]


def _round_trip_exclusion_reason(trade: Dict[str, Any], own: List[Dict[str, Any]]) -> Optional[str]:
    """The exclusion reason of ``trade``, or of the excluded close of its position."""
    reason = _exclusion_reason(trade)
    if reason is not None:
        return reason
    keys = _merged_round_trip_keys(own)
    mine = next((k for k, t in zip(keys, own) if t is trade), None)
    for k, t in zip(keys, own):
        if mine is not None and k == mine:
            r = _exclusion_reason(t)
            if r is not None:
                return f"{r} (same position round trip)"
    return None


def counted_close_rows(closed: List[Dict[str, Any]]) -> int:
    """Raw counted ``paper_closed_trades`` rows (before the round-trip merge)."""
    own = _pipeline_closed_rows(closed)
    return len(own) - len(_excluded_round_trip_rows(own))


def summarize(closed: List[Dict[str, Any]], open_positions: List[Any],
              *, min_trades: int = FREEZE_MIN_TRADES,
              target_trades: int = FREEZE_TARGET_TRADES) -> Dict[str, Any]:
    """Pure summary of pipeline-owned closed trades and open positions."""
    own, excluded = pipeline_owned(closed)
    pnls = [t["realized_pnl"] for t in own if t.get("realized_pnl") is not None]
    wins = sum(1 for p in pnls if p > 0)
    n = len(own)
    n_unrecorded = entry_costs_unrecorded(own)
    return {
        "closed_pipeline_trades": n,
        # Raw counted closed-trade rows; above the count only when a position
        # closed over several fills (merged into one round trip above).
        "closed_pipeline_rows": counted_close_rows(closed),
        "excluded_pipeline_trades": [
            {"trade_id": t.get("trade_id"), "symbol": t.get("symbol"),
             "reason": _round_trip_exclusion_reason(t, excluded)}
            for t in excluded
        ],
        # True when the unverified-close markers could not be read (the rows
        # say so): the count is disclosed, not silently trusted.
        "exclusions_unreadable": any(t.get("unverified_markers_unreadable") for t in closed),
        "min_trades": min_trades,
        "target_trades": target_trades,
        "freeze_can_end": n >= min_trades,
        # Honest nulls, never a fabricated 0 (CONSTRAINT #4).
        "win_rate": (wins / len(pnls)) if pnls else None,
        "total_realized_pnl": sum(pnls) if pnls else None,
        "unmeasured_pnl_trades": n - len(pnls),
        # Counted closes whose realized P&L excludes entry costs (entered
        # before ENTRY_FEES_RECORDED_SINCE, or entry time unknown). Never
        # backfilled: no record of those costs exists (CONSTRAINT #4).
        "entry_costs_unrecorded": n_unrecorded,
        "pnl_basis": _pnl_basis(n_unrecorded, n),
        "open_pipeline_positions": sorted(
            p.symbol for p in open_positions
            if getattr(p, "strategy_id", None) == PIPELINE_STRATEGY_ID
        ),
    }


def _entry_cost_unrecorded(entry_ts: Any) -> bool:
    """True when a trade/position entered before entry fees were recorded
    (or its entry time is unknown, so it cannot be shown to be after)."""
    entry = _parse_ts(entry_ts)
    return entry is None or entry < ENTRY_FEES_RECORDED_SINCE


def entry_costs_unrecorded(own_closed: List[Dict[str, Any]]) -> int:
    """Counted closes whose realized P&L is gross of entry costs."""
    return sum(1 for t in own_closed if _entry_cost_unrecorded(t.get("entry_ts")))


def _pnl_basis(n_unrecorded: int, n: int) -> str:
    if n == 0:
        return "no counted closes"
    if n_unrecorded == 0:
        return "net of entry and exit costs"
    if n_unrecorded == n:
        return "gross of entry costs (all closes predate entry-fee recording, #1194); net of exit costs"
    return (f"mixed: {n_unrecorded} of {n} closes gross of entry costs (entered before "
            f"entry-fee recording, #1194); the rest net of entry and exit costs")


def read_open_entry_costs_unrecorded(store: Any) -> Optional[int]:
    """Open pipeline positions with no recorded entry costs, from the database.

    Flagged when the position predates ``ENTRY_FEES_RECORDED_SINCE`` (or its
    entry time is unknown), or its ``entry_fees`` is NULL, non-finite or 0.0
    (the migration default for rows whose fees were never recorded), or the
    database has no ``entry_fees`` column yet. None when unreadable -- never
    a fabricated 0 (CONSTRAINT #4). Conservative: a post-cutoff fill whose
    real cost was 0.0 is also counted (it cannot be told apart from an
    unrecorded one).
    """
    from sqlalchemy import inspect, text
    try:
        if not _has_table(store.engine, "paper_positions"):
            return 0
        cols = {c["name"] for c in inspect(store.engine).get_columns("paper_positions")}
        fee_col = "entry_fees" if "entry_fees" in cols else "NULL"
        with store.engine.connect() as conn:
            rows = conn.execute(text(
                f"SELECT entry_ts, {fee_col} FROM paper_positions "
                "WHERE qty != 0 AND strategy_id = :sid"), {"sid": PIPELINE_STRATEGY_ID}).fetchall()
    except Exception as exc:  # noqa: BLE001 -- unknown, not zero
        logger.warning("feature_freeze_status: open entry fees unreadable: %s", exc)
        return None
    n = 0
    for entry_ts, fees in rows:
        fee = _finite(fees)
        if _entry_cost_unrecorded(entry_ts) or fee is None or fee <= 0.0:
            n += 1
    return n


# --------------------------------------------------------------------------
# Quality report (observability only; never feeds the freeze gate)
# --------------------------------------------------------------------------

from numeric_utils import safe_float as _finite  # shared finite-number helper (one implementation; 2026-11-19)


def _parse_ts(value: Any) -> Optional[datetime]:
    """Parse an ISO string or datetime into an aware UTC datetime, else None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    else:
        try:
            dt = datetime.fromisoformat(str(value))
        except ValueError:
            return None
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _hold_days(trade: Dict[str, Any]) -> Optional[float]:
    """holding_period_days, else exit_ts - entry_ts, else None (unmeasured)."""
    h = _finite(trade.get("holding_period_days"))
    if h is not None and h >= 0:
        return h
    a, b = _parse_ts(trade.get("entry_ts")), _parse_ts(trade.get("exit_ts"))
    if a is None or b is None or b < a:
        return None
    return (b - a).total_seconds() / 86400.0


def holding_period_stats(own_closed: List[Dict[str, Any]]) -> Dict[str, Any]:
    days = [d for d in (_hold_days(t) for t in own_closed) if d is not None]
    buckets = {"<1d": 0, "1-3d": 0, "3-7d": 0, ">=7d": 0}
    for d in days:
        buckets["<1d" if d < 1 else "1-3d" if d < 3 else "3-7d" if d < 7 else ">=7d"] += 1
    return {
        "n_closed": len(own_closed),
        "n_measured": len(days),
        "n_unmeasured": len(own_closed) - len(days),
        "median_days": statistics.median(days) if days else None,
        "mean_days": (sum(days) / len(days)) if days else None,
        "share_under_1d": (sum(1 for d in days if d < 1) / len(days)) if days else None,
        "buckets": buckets,
    }


def close_reason_counts(own_closed: List[Dict[str, Any]]) -> Dict[str, int]:
    c = Counter((str(t.get("close_reason") or "").strip() or _UNAVAILABLE) for t in own_closed)
    return dict(sorted(c.items()))


def entry_date_stats(own_closed: List[Dict[str, Any]], open_rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    per_date: Counter = Counter()
    missing = 0
    for src in (own_closed, open_rows):
        for r in src:
            ts = _parse_ts(r.get("entry_ts"))
            if ts is None:
                missing += 1
            else:
                per_date[ts.astimezone(_ET).date().isoformat()] += 1
    total = sum(per_date.values())
    return {
        "distinct_entry_dates": len(per_date) if per_date else None,
        "entries_per_date": dict(sorted(per_date.items())),
        "max_entries_single_date": max(per_date.values()) if per_date else None,
        "max_single_date_share": (max(per_date.values()) / total) if total else None,
        "n_entries_without_ts": missing,
    }


def mark_open_positions(rows: List[Dict[str, Any]], marks: Dict[str, Dict[str, Any]],
                        *, now: datetime, is_option: Callable[[str], bool],
                        sectors: Dict[str, str], source: str) -> List[Dict[str, Any]]:
    """Open-position detail. ``marks`` maps SYMBOL -> {"price", "date"}.

    A position with no real mark gets None P&L -- never a cost-basis fallback.
    """
    out = []
    for r in rows:
        sym = str(r["symbol"]).upper().strip()
        qty, avg = _finite(r.get("qty")), _finite(r.get("avg_entry_price"))
        entry = _parse_ts(r.get("entry_ts"))
        days_held = ((now - entry).total_seconds() / 86400.0) if entry else None
        m = None if is_option(sym) else marks.get(sym)
        px = _finite(m.get("price")) if m else None
        if px is not None and px <= 0:
            px = None
        mark_date = m.get("date") if (m and px is not None) else None
        age = None
        if mark_date:
            try:
                age = (now.astimezone(_ET).date()
                       - datetime.fromisoformat(str(mark_date)[:10]).date()).days
            except ValueError:
                age = None
        pnl = pct = None
        if px is not None and qty not in (None, 0.0) and avg is not None and avg > 0:
            pnl = (px - avg) * qty  # short (qty<0) gives (avg - px) * |qty|
            pct = (px - avg) / avg * (1 if qty > 0 else -1)
        out.append({
            "symbol": sym,
            "side": None if qty is None else ("long" if qty > 0 else "short"),
            "qty": qty, "avg_entry_price": avg,
            "entry_ts": entry.isoformat() if entry else None,
            "days_held": days_held,
            "mark_price": px,
            "mark_source": source if px is not None else _UNAVAILABLE,
            "mark_date": mark_date, "mark_age_days": age,
            "unrealized_pnl": pnl, "unrealized_pnl_pct": pct,
            "sector": sectors.get(sym) or _UNAVAILABLE,
        })
    return out


def open_summary(open_marked: List[Dict[str, Any]]) -> Dict[str, Any]:
    pnls = [p["unrealized_pnl"] for p in open_marked if p["unrealized_pnl"] is not None]
    held = [p["days_held"] for p in open_marked if p["days_held"] is not None]
    return {
        "n_open": len(open_marked),
        "n_marked": len(pnls),
        "n_unmarked": len(open_marked) - len(pnls),
        "total_unrealized_pnl": sum(pnls) if pnls else None,  # marked rows only
        "median_days_held": statistics.median(held) if held else None,
    }


def sector_concentration(open_marked: List[Dict[str, Any]], own_closed: List[Dict[str, Any]],
                         sectors: Dict[str, str]) -> Dict[str, Any]:
    notional: Dict[str, float] = {}
    count: Counter = Counter()
    unknown = 0
    for p in open_marked:
        sec = p["sector"]
        if sec == _UNAVAILABLE or p["qty"] is None or p["avg_entry_price"] is None:
            unknown += 1
            continue
        count[sec] += 1
        notional[sec] = notional.get(sec, 0.0) + abs(p["qty"]) * p["avg_entry_price"]
    total = sum(notional.values())
    by_sector = {s: {"n_positions": count[s], "share": (n / total) if total > 1e-12 else None}
                 for s, n in sorted(notional.items(), key=lambda kv: -kv[1])}
    top = next(iter(by_sector), None)
    closed_c = Counter(sectors.get(str(t.get("symbol", "")).upper()) or _UNAVAILABLE
                       for t in own_closed)
    return {
        "basis": "cost_basis_notional",
        "by_sector": by_sector,
        "top_sector": top,
        "top_sector_share": by_sector[top]["share"] if top else None,
        "n_unknown_sector": unknown,
        "closed_trades_by_sector": dict(sorted(closed_c.items())),
    }


def build_quality(own_closed: List[Dict[str, Any]], open_rows: List[Dict[str, Any]],
                  marks: Dict[str, Dict[str, Any]], sectors: Dict[str, str],
                  *, now: datetime, is_option: Callable[[str], bool], source: str,
                  scores: Optional[Dict[str, Optional[float]]] = None,
                  runup_fn: Optional[Callable[[str, Optional[str]], Dict[int, Optional[float]]]] = None,
                  n_bootstraps: int = DEFAULT_INDEPENDENCE_BOOTSTRAPS,
                  ) -> Dict[str, Any]:
    marked = mark_open_positions(open_rows, marks, now=now, is_option=is_option,
                                 sectors=sectors, source=source)
    if runup_fn is None:  # no price history supplied: every run-up is unavailable
        runup_fn = lambda _s, _d: {n: None for n in RUNUP_WINDOWS}  # noqa: E731
    return {
        "entry_runup": build_entry_runup(own_closed, open_rows, marked, scores or {}, runup_fn),
        "independence": independence_stats(own_closed, n_bootstraps=n_bootstraps),
        "holding_period": holding_period_stats(own_closed),
        "close_reasons": close_reason_counts(own_closed),
        "entries": entry_date_stats(own_closed, open_rows),
        "open_positions": marked,
        "open_summary": open_summary(marked),
        "sector_concentration": sector_concentration(marked, own_closed, sectors),
        "closed_vs_open": {"closed_pipeline_trades": len(own_closed),
                           "open_pipeline_positions": len(open_rows)},
        "mark_source": source,
    }


# --------------------------------------------------------------------------
# Independent bets: session-clustered statistics (observability only)
#
# Trades entered in the same ET session share one market day and one scoring
# pass, so their outcomes are correlated. Resampling whole sessions instead of
# single trades shows how much the sample really knows (design effect,
# effective n). REPORTING ONLY: production Kelly is unchanged
# (sizing/kelly.py::aggregate_kelly_lower_bound).
# --------------------------------------------------------------------------


def _kelly_fraction_cap() -> tuple:
    """Production KELLY_FRACTION / KELLY_CAP, so the diagnostic Kelly uses the same knobs."""
    try:
        from settings import settings as _s

        return float(_s.KELLY_FRACTION), float(_s.KELLY_CAP), "settings"
    except Exception as exc:  # noqa: BLE001 -- disclosed, never silent
        logger.debug("kelly settings unreadable: %s", exc)
        return 0.5, 0.20, "field defaults (settings unreadable)"


def independence_stats(own_closed: List[Dict[str, Any]], *,
                       n_bootstraps: int = DEFAULT_INDEPENDENCE_BOOTSTRAPS) -> Dict[str, Any]:
    """Session-clustered view of the counted closed trades (never raises)."""
    try:
        from validation.cluster_bootstrap import DEFAULT_SEED, cluster_bootstrap_stats

        fraction, cap, knob_source = _kelly_fraction_cap()
        rets = [_trade_result_closed(t) for t in own_closed]
        sessions = [_entry_et_date(t.get("entry_ts")) for t in own_closed]
        out = cluster_bootstrap_stats(
            [float("nan") if r is None else r for r in rets], sessions,
            n_bootstraps=n_bootstraps, seed=DEFAULT_SEED, fraction=fraction, cap=cap)
    except Exception as exc:  # noqa: BLE001 -- informational block; the gate never depends on it
        logger.warning("feature_freeze_status: independence stats failed: %s", exc)
        return {"error": f"{type(exc).__name__}: {exc}"}
    out["cluster_unit"] = "entry session (US/Eastern date of entry_ts)"
    out["return_basis"] = "side-aware price return (exit - entry) / entry, per closed trade"
    out["n_without_return_or_session"] = out.pop("n_dropped")
    out["kelly"]["knob_source"] = knob_source
    out["kelly"]["basis"] = (
        "diagnostic only: these counted paper_closed_trades rows, all of them; production Kelly "
        "reads the transactions ledger since KELLY_SAMPLE_START_DATE (last 100 trades)")
    return out


def _fmt_ci(ci: Optional[Dict[str, float]], spec: str = "+.1%") -> str:
    return "n/a" if ci is None else f"({ci['low']:{spec}}, {ci['high']:{spec}})"


def format_independence(ind: Optional[Dict[str, Any]]) -> List[str]:
    if not ind or "error" in ind:
        return ["  Independent bets: unavailable" + (f" ({ind['error']})" if ind else "")]
    r = ind["reasons"]
    per = ", ".join(f"{k}={v}" for k, v in ind["trades_per_cluster"].items()) or "none"
    lines = [
        "",
        f"Independent bets ({ind['n_trades']} closed trades with a return; "
        f"{ind['n_without_return_or_session']} without a return or entry time; "
        f"B={ind['n_bootstraps']}, seed {ind['seed']})",
        f"  Entry sessions: {ind['n_clusters']} distinct; trades per session: {per}",
        f"  Largest session {_fmt(ind['max_cluster_share'], '.0%')} of trades; "
        f"top 3 sessions {_fmt(ind['top3_cluster_share'], '.0%')}",
        f"  Mean trade return {_fmt(ind['mean_return'], '+.2%')}; 95% CI resampling trades "
        f"{_fmt_ci(ind['mean_ci_iid'])}" + (f" [{r['iid']}]" if 'iid' in r else "")
        + f"; resampling sessions {_fmt_ci(ind['mean_ci_cluster'])}"
        + (f" [{r['cluster']}]" if 'cluster' in r else ""),
        _design_effect_line(ind),
    ]
    k = ind["kelly"]
    if k.get("reason") and k.get("iid") is None:
        lines.append(f"  Bootstrap Kelly (diagnostic): unavailable ({k['reason']})")
    else:
        iid, cl = k.get("iid"), k.get("cluster")
        lines.append(
            f"  Bootstrap Kelly 5th pct (diagnostic, fraction {k['fraction']:g}, cap {k['cap']:g}): "
            f"resampling trades {_fmt(iid and iid['k5'], '.4f')}, resampling sessions "
            f"{_fmt(cl and cl['k5'], '.4f')}" + (f" [{k['reason']}]" if k.get("reason") else "")
            + f"; point {_fmt(k['point'], '.4f')}")
    for note in [*ind["notes"], *k.get("notes", [])]:
        lines.append(f"  Note: {note}")
    if ind.get("effective_n_caveat"):
        lines.append(f"  Note: {ind['effective_n_caveat']}")
    return lines


def _design_effect_line(ind: Dict[str, Any]) -> str:
    """Design effect + effective n with their 95% intervals, or the reason they are None."""
    r = ind.get("reasons") or {}
    deff, n = ind.get("design_effect"), ind["n_trades"]
    if deff is None:
        return f"  Design effect / effective n: n/a [{r.get('design_effect', 'unavailable')}]"
    dci, nci = ind.get("design_effect_ci"), ind.get("effective_n_ci")
    icc = ind.get("icc")
    line = (f"  Design effect {deff:.2f} (95% CI {_fmt_ci(dci, '.2f')}"
            + (f"; ICC {icc:.2f}" if icc is not None else "") + ")"
            f" -> effective n {_fmt(ind.get('effective_n'), '.1f')} "
            f"(95% CI {_fmt_ci(nci, '.1f')}) of {n}, an upper bound")
    if r.get("design_effect"):
        line += f" [{r['design_effect']}]"
    return line


# --------------------------------------------------------------------------
# Entry score / pre-entry run-up report (observability only)
#
# Tracks the pattern in docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md
# ("Root cause 1": entries clump on a few regime-flip days; "Root cause 2": the
# score ranks the most-extended names highest). Run-up uses ``price_bars``
# closes strictly BEFORE the entry date (ET), so it is lookahead-free.
# --------------------------------------------------------------------------

RUNUP_WINDOWS = (20, 60)
HIGH_SCORE_CUTOFF = 90.0
MIN_CORRELATION_N = 5


def _entry_et_date(entry_ts: Any) -> Optional[str]:
    ts = _parse_ts(entry_ts)
    return None if ts is None else ts.astimezone(_ET).date().isoformat()


def _runups_from_closes(closes_desc: List[float]) -> Dict[int, Optional[float]]:
    """``closes_desc``: pre-entry closes, newest first. An N-day return needs N+1 closes."""
    out: Dict[int, Optional[float]] = {}
    for n in RUNUP_WINDOWS:
        if len(closes_desc) < n + 1 or closes_desc[n] <= 0:
            out[n] = None
        else:
            out[n] = closes_desc[0] / closes_desc[n] - 1.0
    return out


def _read_pre_entry_runups(engine: Any, symbol: str, entry_date: Optional[str]) -> Dict[int, Optional[float]]:
    """Trailing 20/60-trading-day returns from closes strictly before ``entry_date``."""
    none = {n: None for n in RUNUP_WINDOWS}
    if entry_date is None or not _has_table(engine, "price_bars"):
        return none
    from sqlalchemy import text
    try:
        with engine.connect() as conn:
            rows = conn.execute(text(
                "SELECT close FROM price_bars WHERE symbol = :s AND date < :d AND close IS NOT NULL "
                "ORDER BY date DESC LIMIT :n"),
                {"s": symbol, "d": entry_date, "n": max(RUNUP_WINDOWS) + 1}).fetchall()
    except Exception as exc:  # noqa: BLE001
        logger.debug("pre-entry bars read failed: %s", exc)
        return none
    closes = [c for c in (_finite(r[0]) for r in rows) if c is not None]
    return _runups_from_closes(closes)


def _read_snapshot_scores(engine: Any, snapshot_ids: List[Any]) -> Dict[str, Optional[float]]:
    """``paper_entry_snapshots.signal_score`` by snapshot_id (read-only; missing -> absent)."""
    ids = sorted({str(i) for i in snapshot_ids if i})
    if not ids or not _has_table(engine, "paper_entry_snapshots"):
        return {}
    from sqlalchemy import text
    out: Dict[str, Optional[float]] = {}
    try:
        with engine.connect() as conn:
            for sid in ids:
                row = conn.execute(text(
                    "SELECT signal_score FROM paper_entry_snapshots WHERE snapshot_id = :i"),
                    {"i": sid}).fetchone()
                if row is not None:
                    out[sid] = _finite(row[0])
    except Exception as exc:  # noqa: BLE001
        logger.debug("snapshot score read failed: %s", exc)
        return {}
    return out


def _pearson(xs: List[float], ys: List[float]) -> Dict[str, Any]:
    n = len(xs)
    if n < MIN_CORRELATION_N:
        return {"n": n, "correlation": None,
                "reason": f"n={n} < {MIN_CORRELATION_N} paired observations"}
    mx, my = sum(xs) / n, sum(ys) / n
    sxx = sum((x - mx) ** 2 for x in xs)
    syy = sum((y - my) ** 2 for y in ys)
    if sxx < 1e-12 or syy < 1e-12:
        return {"n": n, "correlation": None, "reason": "zero variance in one series"}
    sxy = sum((x - mx) * (y - my) for x, y in zip(xs, ys))
    return {"n": n, "correlation": sxy / (sxx * syy) ** 0.5, "reason": None}


def _trade_result_closed(t: Dict[str, Any]) -> Optional[float]:
    entry, exit_ = _finite(t.get("entry_price")), _finite(t.get("exit_price"))
    if entry is None or exit_ is None or entry <= 0:
        return None
    # transactions_store closed rows carry the position side: "buy" long, "sell" short.
    sign = -1.0 if str(t.get("side") or "").upper() in ("SHORT", "SELL") else 1.0
    return sign * (exit_ - entry) / entry


def build_entry_runup(own_closed: List[Dict[str, Any]], open_rows: List[Dict[str, Any]],
                      open_marked: List[Dict[str, Any]], scores: Dict[str, Optional[float]],
                      runup_fn: Callable[[str, Optional[str]], Dict[int, Optional[float]]]) -> Dict[str, Any]:
    """Per-trade entry score, pre-entry run-up and result, plus the summary statistics.

    ``open_marked`` is ``mark_open_positions`` output, aligned with ``open_rows``.
    Anything unmeasurable is None (never 0): the correlations only use rows where
    both values exist and report n.
    """
    trades: List[Dict[str, Any]] = []
    for t in own_closed:
        trades.append({"row": t, "status": "closed", "result": _trade_result_closed(t)})
    for r, m in zip(open_rows, open_marked):
        trades.append({"row": r, "status": "open", "result": m.get("unrealized_pnl_pct")})
    detail: List[Dict[str, Any]] = []
    for item in trades:
        row = item["row"]
        sym = str(row.get("symbol") or "").upper()
        edate = _entry_et_date(row.get("entry_ts"))
        ru = runup_fn(sym, edate) if sym else {n: None for n in RUNUP_WINDOWS}
        closed = item["status"] == "closed"
        detail.append({
            "symbol": sym, "status": item["status"], "entry_date": edate,
            "entry_score": scores.get(str(row.get("entry_snapshot_id") or "")),
            "runup_20d": ru.get(20), "runup_60d": ru.get(60),
            "result_pct": item["result"],
            "result_basis": "realized" if closed else "unrealized",
            "close_reason": (str(row.get("close_reason") or "").strip() or _UNAVAILABLE) if closed else None,
        })

    def _corr(key: str) -> Dict[str, Any]:
        pairs = [(d[key], d["result_pct"]) for d in detail
                 if d[key] is not None and d["result_pct"] is not None]
        return _pearson([p[0] for p in pairs], [p[1] for p in pairs])

    scored = [d for d in detail if d["entry_score"] is not None and d["result_pct"] is not None]
    hi = [d["result_pct"] for d in scored if d["entry_score"] >= HIGH_SCORE_CUTOFF]
    lo = [d["result_pct"] for d in scored if d["entry_score"] < HIGH_SCORE_CUTOFF]
    return {
        "basis": "result = realized return (closed) or latest stored close vs entry (open, unrealized)",
        "n_trades": len(detail),
        "n_with_score": sum(1 for d in detail if d["entry_score"] is not None),
        "n_with_runup_20d": sum(1 for d in detail if d["runup_20d"] is not None),
        "n_with_runup_60d": sum(1 for d in detail if d["runup_60d"] is not None),
        "n_with_result": sum(1 for d in detail if d["result_pct"] is not None),
        "trades": detail,
        "correlation_result_vs_score": _corr("entry_score"),
        "correlation_result_vs_runup_20d": _corr("runup_20d"),
        "correlation_result_vs_runup_60d": _corr("runup_60d"),
        "score_cutoff": HIGH_SCORE_CUTOFF,
        "mean_result_score_ge_cutoff": {"n": len(hi), "mean": (sum(hi) / len(hi)) if hi else None},
        "mean_result_score_lt_cutoff": {"n": len(lo), "mean": (sum(lo) / len(lo)) if lo else None},
        "entry_clustering": entry_date_stats(own_closed, open_rows),
        "exit_mix": close_reason_counts(own_closed),
    }


def _fmt_corr(c: Dict[str, Any]) -> str:
    return (f"{c['correlation']:+.2f} (n={c['n']})" if c["correlation"] is not None
            else f"n/a (n={c['n']}; {c['reason']})")


def format_entry_runup(e: Optional[Dict[str, Any]]) -> List[str]:
    if not e or "error" in e:
        return ["  Entry score / run-up: unavailable" + (f" ({e['error']})" if e else "")]
    cl = e["entry_clustering"]
    hi, lo = e["mean_result_score_ge_cutoff"], e["mean_result_score_lt_cutoff"]
    lines = [
        "",
        f"Entry score and pre-entry run-up ({e['n_trades']} counted trades, closed + open; "
        "open = unrealized)",
        f"  Coverage: score {e['n_with_score']}, 20d run-up {e['n_with_runup_20d']}, "
        f"60d run-up {e['n_with_runup_60d']}, result {e['n_with_result']}",
        f"  Correlation of result with entry score: {_fmt_corr(e['correlation_result_vs_score'])}",
        f"  Correlation of result with 20d run-up: {_fmt_corr(e['correlation_result_vs_runup_20d'])}",
        f"  Correlation of result with 60d run-up: {_fmt_corr(e['correlation_result_vs_runup_60d'])}",
        f"  Mean result, score >= {e['score_cutoff']:.0f}: {_fmt(hi['mean'], '+.1%')} (n={hi['n']}); "
        f"score < {e['score_cutoff']:.0f}: {_fmt(lo['mean'], '+.1%')} (n={lo['n']})",
        f"  Entry clustering: {_fmt(cl['distinct_entry_dates'], 'd')} distinct ET entry dates, "
        f"largest day {_fmt(cl['max_entries_single_date'], 'd')} "
        f"({_fmt(cl['max_single_date_share'], '.0%')} of entries)",
        "  Exit mix (closed): " + (", ".join(f"{k}={v}" for k, v in e["exit_mix"].items()) or "none"),
    ]
    for d in e["trades"]:
        lines.append(
            f"    {d['symbol']:<6} {d['status']:<6} {d['entry_date'] or 'n/a'}  "
            f"score {_fmt(d['entry_score'], '.0f')}  20d {_fmt(d['runup_20d'], '+.1%')}  "
            f"60d {_fmt(d['runup_60d'], '+.1%')}  result {_fmt(d['result_pct'], '+.1%')} ({d['result_basis']})")
    return lines


def _has_table(engine: Any, name: str) -> bool:
    from sqlalchemy import inspect
    try:
        return bool(inspect(engine).has_table(name))
    except Exception:
        return False


def _read_open_pipeline_rows(store: Any) -> List[Dict[str, Any]]:
    """Open pipeline positions straight from the database (no marking)."""
    from data.paper_account_store import PaperPosition
    if not _has_table(store.engine, "paper_positions"):
        return []
    session = store.Session()
    try:
        rows = (session.query(PaperPosition)
                .filter(PaperPosition.qty != 0, PaperPosition.strategy_id == PIPELINE_STRATEGY_ID)
                .all())
        return [{"symbol": p.symbol, "qty": float(p.qty),
                 "avg_entry_price": float(p.avg_entry_price), "entry_ts": p.entry_ts,
                 "entry_snapshot_id": getattr(p, "entry_snapshot_id", None)}
                for p in rows]
    finally:
        session.close()


def _read_stored_closes(engine: Any, symbols: List[str]) -> Dict[str, Dict[str, Any]]:
    """Latest stored ``price_bars.close`` per symbol (read-only SQL, no network)."""
    if not symbols or not _has_table(engine, "price_bars"):
        return {}
    from sqlalchemy import text
    out: Dict[str, Dict[str, Any]] = {}
    try:
        with engine.connect() as conn:
            for sym in symbols:
                row = conn.execute(text(
                    "SELECT date, close FROM price_bars WHERE symbol = :s AND close IS NOT NULL "
                    "ORDER BY date DESC LIMIT 1"), {"s": sym}).fetchone()
                if row is not None:
                    out[sym] = {"price": row[1], "date": str(row[0])[:10]}
    except Exception as exc:  # noqa: BLE001
        logger.debug("stored close read failed: %s", exc)
        return {}
    return out


def _read_sectors(engine: Any, symbols: List[str]) -> Dict[str, str]:
    """Sector from the latest fundamentals_history raw_json (read-only, no network)."""
    if not symbols or not _has_table(engine, "fundamentals_history"):
        return {}
    from sqlalchemy import text
    out: Dict[str, str] = {}
    try:
        with engine.connect() as conn:
            for sym in symbols:
                row = conn.execute(text(
                    "SELECT raw_json FROM fundamentals_history WHERE symbol = :s "
                    "AND raw_json IS NOT NULL ORDER BY as_of DESC LIMIT 1"), {"s": sym}).fetchone()
                if row and row[0]:
                    try:
                        sec = json.loads(row[0]).get("sector")
                    except (ValueError, AttributeError):
                        sec = None
                    if isinstance(sec, str) and sec.strip():
                        out[sym] = sec.strip()
    except Exception as exc:  # noqa: BLE001
        logger.debug("sector read failed: %s", exc)
        return {}
    return out


def _live_marks(symbols: List[str]) -> Dict[str, Dict[str, Any]]:
    """Opt-in live quotes. Absent symbols stay absent (-> None), never cost basis."""
    try:
        from pilots.price_provider import get_latest_prices
        px = get_latest_prices(list(symbols)) or {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("live quote fetch failed: %s", exc)
        return {}
    today = datetime.now(_ET).date().isoformat()
    return {str(k).upper(): {"price": v, "date": today} for k, v in px.items()}


def collect_quality(store: Any, own_closed: List[Dict[str, Any]], *, live_quotes: bool = False,
                    now: Optional[datetime] = None,
                    n_bootstraps: int = DEFAULT_INDEPENDENCE_BOOTSTRAPS) -> Dict[str, Any]:
    from data.paper_account_store import _is_option_symbol
    now = now or datetime.now(timezone.utc)
    open_rows = _read_open_pipeline_rows(store)
    open_syms = sorted({str(r["symbol"]).upper() for r in open_rows})
    stock_syms = [s for s in open_syms if not _is_option_symbol(s)]
    if live_quotes:
        marks, source = _live_marks(stock_syms), "live_quote"
    else:
        marks, source = _read_stored_closes(store.engine, stock_syms), "stored_close"
    all_syms = sorted((set(open_syms) | {str(t.get("symbol", "")).upper() for t in own_closed}) - {""})
    sectors = _read_sectors(store.engine, all_syms)
    scores = _read_snapshot_scores(
        store.engine, [r.get("entry_snapshot_id") for r in [*own_closed, *open_rows]])
    return build_quality(own_closed, open_rows, marks, sectors, now=now,
                         is_option=_is_option_symbol, source=source, scores=scores,
                         runup_fn=lambda sym, d: _read_pre_entry_runups(store.engine, sym, d),
                         n_bootstraps=n_bootstraps)


def _fmt(v: Optional[float], spec: str, na: str = "n/a") -> str:
    return na if v is None else format(v, spec)


def _usd(v: Optional[float]) -> str:
    return "n/a" if v is None else f"${v:,.2f}"


def format_quality(q: Dict[str, Any]) -> List[str]:
    if "error" in q:
        return [f"Quality report unavailable: {q['error']}"]
    hp, en, os_, sc = q["holding_period"], q["entries"], q["open_summary"], q["sector_concentration"]
    lines = ["", "Trade quality (informational; not part of the gate)"]
    low = " (low sample)" if hp["n_measured"] < _LOW_SAMPLE_N else ""
    lines.append(
        f"  Hold time of closed trades: median {_fmt(hp['median_days'], '.2f')}d, "
        f"mean {_fmt(hp['mean_days'], '.2f')}d, under 1d {_fmt(hp['share_under_1d'], '.0%')} "
        f"(n={hp['n_measured']} measured, {hp['n_unmeasured']} unmeasured){low}")
    lines.append("  Hold buckets: " + ", ".join(f"{k}={v}" for k, v in hp["buckets"].items()))
    lines.append("  Close reasons: "
                 + (", ".join(f"{k}={v}" for k, v in q["close_reasons"].items()) or "none"))
    lines.append(
        f"  Entry dates: {_fmt(en['distinct_entry_dates'], 'd')} distinct; largest single-day "
        f"clump {_fmt(en['max_entries_single_date'], 'd')} "
        f"({_fmt(en['max_single_date_share'], '.0%')} of entries; "
        f"{en['n_entries_without_ts']} without timestamp)")
    cvo = q["closed_vs_open"]
    lines.append(f"  Closed vs open pipeline: {cvo['closed_pipeline_trades']} closed, "
                 f"{cvo['open_pipeline_positions']} open (open positions never count toward the gate)")
    lines.append(
        f"  Open positions ({os_['n_marked']}/{os_['n_open']} marked from {q['mark_source']}): "
        f"unrealized {_usd(os_['total_unrealized_pnl'])}, "
        f"median days held {_fmt(os_['median_days_held'], '.1f')}")
    for p in q["open_positions"]:
        stale = f" STALE({p['mark_age_days']}d)" if (p["mark_age_days"] or 0) > _STALE_MARK_DAYS else ""
        lines.append(
            f"    {p['symbol']:<6} {p['sector']:<20} held {_fmt(p['days_held'], '.1f')}d  "
            f"mark {_fmt(p['mark_price'], '.2f')} ({p['mark_date'] or 'n/a'}){stale}  "
            f"P&L {_usd(p['unrealized_pnl'])} ({_fmt(p['unrealized_pnl_pct'], '+.1%')})")
    if sc["by_sector"]:
        lines.append("  Sector concentration (cost basis): " + ", ".join(
            f"{k} {_fmt(v['share'], '.0%')} ({v['n_positions']})"
            for k, v in sc["by_sector"].items())
            + (f"; {sc['n_unknown_sector']} unknown" if sc["n_unknown_sector"] else ""))
    else:
        lines.append("  Sector concentration: unavailable")
    lines.extend(format_independence(q.get("independence")))
    lines.extend(format_entry_runup(q.get("entry_runup")))
    return lines


def collect_status(min_trades: int = FREEZE_MIN_TRADES, *, live_quotes: bool = False,
                   store: Any = None, kelly_closed_df: Any = None,
                   n_bootstraps: int = DEFAULT_INDEPENDENCE_BOOTSTRAPS) -> Dict[str, Any]:
    """The full freeze status dict: ``summarize(...)`` plus a ``quality`` block.

    The one shared entry point for the CLI (``main``) and the Pilots API's
    ``GET /readiness`` (``pilots/readiness.py``). ``store`` defaults to a
    read-only ``PaperAccountStore``; opening it or reading closed trades may
    raise (callers decide how to degrade). The quality block is informational
    only: its own failure becomes ``{"error": ...}`` and never changes the
    gate fields. It reads the database only (no network) unless
    ``live_quotes`` is set. ``kelly_pace`` (``sizing/kelly_pace.py``) is the
    Kelly sample's pace and projected fill date, read from the transactions
    ledger Kelly reads (``kelly_closed_df`` overrides that read, for tests).
    """
    if store is None:
        from data.paper_account_store import PaperAccountStore

        store = PaperAccountStore(readonly=True)
    closed = store.get_full_closed_trades(limit=1_000_000)
    # Database only: get_open_positions() would mark every position over the
    # network, and this read-only status check must never depend on quotes.
    open_positions_error: Optional[str] = None
    try:
        open_positions = [
            SimpleNamespace(symbol=sym, strategy_id=PIPELINE_STRATEGY_ID)
            for sym in store.open_position_symbols(PIPELINE_STRATEGY_ID)
        ]
    except Exception as exc:  # noqa: BLE001
        # A failed read is NOT "no open positions" (CONSTRAINT #4): report the
        # list as unknown with its reason. The gate never depends on it.
        logger.warning("feature_freeze_status: open positions unreadable: %s", exc)
        open_positions = []
        open_positions_error = f"{type(exc).__name__}: {exc}"
    s = summarize(closed, open_positions, min_trades=min_trades)
    if open_positions_error is not None:
        s["open_pipeline_positions"] = None
    s["open_positions_error"] = open_positions_error
    # Disclosure only; never changes the gate.
    s["entry_costs_unrecorded_open"] = read_open_entry_costs_unrecorded(store)
    # Quality report: informational only. A failure here must never change the
    # gate result or the exit code, both of which are fixed by ``s`` above.
    try:
        own_closed, _excluded = pipeline_owned(closed)
        s["quality"] = collect_quality(store, own_closed, live_quotes=live_quotes,
                                       n_bootstraps=n_bootstraps)
    except Exception as exc:  # noqa: BLE001
        s["quality"] = {"error": f"{type(exc).__name__}: {exc}"}
    # Kelly sample pace / ETA (backlog F5): informational, never changes the
    # gate. Reads the transactions ``trades`` ledger Kelly reads (not the paper
    # ledger counted above) and never raises.
    from sizing.kelly_pace import collect_kelly_pace

    s["kelly_pace"] = collect_kelly_pace(kelly_closed_df)
    return s


def format_kelly_pace(k: Optional[Dict[str, Any]]) -> str:
    """One line: Kelly sample size, pace and projected fill date (or why not)."""
    if not k:
        return "Kelly sample pace: unavailable"
    if k.get("n_sample") is None:
        return f"Kelly sample pace: unavailable ({k.get('reason')})"
    pace = k.get("trades_per_week")
    pace_txt = "n/a" if pace is None else f"{pace:.2f}/week over {k.get('observed_weeks', 0):.1f} weeks"
    head = (f"Kelly sample: {k['n_sample']} of {k['kelly_min_trades']} model trades since "
            f"{k.get('kelly_sample_start_date') or 'the start'} ({k['trades_needed']} needed); pace {pace_txt}")
    if k.get("status") == "projected":
        return f"{head}; projected full around {k['projected_date']} (straight line)"
    if k.get("status") == "reached":
        return f"{head}; sample full"
    return f"{head}; projected date unavailable ({k.get('reason')})"


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[1])
    parser.add_argument("--min", type=int, default=FREEZE_MIN_TRADES)
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--live-quotes", action="store_true",
                        help="mark open positions from live quotes (network) instead of stored closes")
    parser.add_argument("--bootstraps", type=int, default=DEFAULT_INDEPENDENCE_BOOTSTRAPS,
                        help="bootstrap resamples for the independent-bets block (default 10000)")
    args = parser.parse_args(argv)

    s = collect_status(args.min, live_quotes=args.live_quotes, n_bootstraps=args.bootstraps)

    if args.json:
        print(json.dumps(s, indent=2))
    else:
        # The step-7 feature freeze ended 2026-11-24; the count is now the paper
        # track record. The exit code still compares against --min (informational).
        print(f"Paper track record: {s['closed_pipeline_trades']} closed pipeline paper "
              f"trades (target {s['target_trades']}).")
        if s.get("closed_pipeline_rows", s["closed_pipeline_trades"]) != s["closed_pipeline_trades"]:
            print(f"  ({s['closed_pipeline_rows']} closed-trade rows: positions closed over "
                  f"several fills count once per round trip)")
        wr = "n/a" if s["win_rate"] is None else f"{s['win_rate']:.0%}"
        pnl = "n/a" if s["total_realized_pnl"] is None else f"${s['total_realized_pnl']:,.2f}"
        if s["open_pipeline_positions"] is None:
            open_txt = f"unavailable ({s.get('open_positions_error')})"
        else:
            open_txt = ", ".join(s["open_pipeline_positions"]) or "none"
        print(f"Win rate {wr}; realized P&L {pnl}; open pipeline positions: {open_txt}")
        if s.get("entry_costs_unrecorded"):
            print(f"Realized P&L is gross of entry costs for {s['entry_costs_unrecorded']} of "
                  f"{s['closed_pipeline_trades']} closes (entered before entry-fee recording "
                  f"began, #1194, {ENTRY_FEES_RECORDED_SINCE:%Y-%m-%d}); those costs were never "
                  "recorded and are not estimated here.")
        open_unrec = s.get("entry_costs_unrecorded_open")
        if open_unrec is None:
            print("Open positions' entry costs: unavailable (entry fees unreadable).")
        elif open_unrec:
            print(f"{open_unrec} open pipeline position(s) have no recorded entry costs; "
                  "their eventual realized P&L will be gross of entry costs too.")
        for ex in s["excluded_pipeline_trades"]:
            print(f"Excluded from the count: trade {ex['trade_id']} {ex['symbol']} -- {ex['reason']}")
        if s.get("exclusions_unreadable"):
            print(f"WARNING: {EXCLUSIONS_UNREADABLE_NOTE}")
        print(format_kelly_pace(s.get("kelly_pace")))
        for line in format_quality(s["quality"]):
            print(line)
    return 0 if s["freeze_can_end"] else 2


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
