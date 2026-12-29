import logging
import math
from typing import Any, Dict, List, Optional

from pilots.catalog import list_pilots, Pilot
from data.paper_account_store import PaperAccountStore
from validation.pbo_basis import pbo_basis_of
from validation.validation_history_store import ValidationHistoryStore

logger = logging.getLogger(__name__)

LEGACY_STRATEGY_ID_ALIASES: Dict[str, str] = {
    "Dispersion Arbitrage": "dispersion-trading",
    "Copula Stat Arb": "copula-stat-arb",
    "0DTE Momentum Breakout": "zero-dte-momentum-breakout",
    "Earnings Crush": "earnings-crush",
    "Put Credit Spread": "put-credit-spread",
    "Call Credit Spread": "call-credit-spread",
    "Call Debit Spread": "call-debit-spread",
    "Put Debit Spread": "put-debit-spread",
    "Covered Call": "covered-call",
    "Iron Condor": "iron-condor",
}

# The options Pilots were removed from the catalog with the options desk
# (2026-09, step 4a). Historical paper trades recorded under their ids (or
# under the legacy free-text labels above) still group here, and render as
# honest, clearly-labelled retired rows -- never as a live Pilot and never
# with a predicted (backtest) side.
RETIRED_OPTIONS_PILOT_NAMES: Dict[str, str] = {
    "earnings-crush": "Earnings Volatility Crush",
    "dispersion-trading": "Dispersion Trading",
    "zero-dte-momentum-breakout": "0DTE Momentum Breakout",
    "copula-stat-arb": "Copula Stat Arb",
    "put-credit-spread": "Put Credit Spread",
    "call-credit-spread": "Call Credit Spread",
    "call-debit-spread": "Call Debit Spread",
    "put-debit-spread": "Put Debit Spread",
    "covered-call": "Covered Call",
    "iron-condor": "Iron Condor",
}

MIN_TRADES_FOR_VERDICT = 10

SLEEVES_UNREADABLE_REASON = "paper-sleeves ledger unreadable"


def _is_sleeve_bucket(norm_id: str) -> bool:
    """A bucket whose trades live (partly) on the paper-sleeves ledger after
    the switch: module and rule-arm sleeves, and a Pilot's forward-test
    sleeves (which fold into the Pilot's bucket)."""
    from execution.forward_test_ids import FORWARD_TEST_LABELS

    low = norm_id.strip().lower()
    return low.startswith(("module/", "rulearm/")) or norm_id in set(FORWARD_TEST_LABELS.values())


def _unavailable_actual(reason: str) -> Dict[str, Any]:
    """An actual side that is withheld, not zero (CONSTRAINT #4)."""
    return {
        "trade_count": None,
        "unmeasured_trade_count": None,
        "win_rate": None,
        "avg_realized_pnl_pct": None,
        "realized_sharpe_proxy": None,
        "max_cumulative_drawdown_usd": None,
        "total_realized_pnl_usd": None,
        "first_exit_ts": None,
        "last_exit_ts": None,
        "reason": reason,
    }


def _normalize_strategy_id(raw: str) -> str:
    """Strip 'Follow:' prefix if present, then apply the legacy alias map."""
    if not raw:
        return ""
    if raw.startswith("Follow:"):
        raw = raw[7:]
    # A paper forward-test sleeve ("<pilot>/<variant>",
    # execution/forward_test_sleeves.py) counts toward its Pilot; the
    # per-variant split is GET /strategy/forward-tests.
    from execution.forward_test_ids import sleeve_label

    label = sleeve_label(raw)
    if label is not None:
        return label
    return LEGACY_STRATEGY_ID_ALIASES.get(raw, raw)


def _predicted_side(pilot: Pilot, db_latest: Dict[str, Dict[str, Any]]) -> Dict[str, Any]:
    """Return the validation metrics (predicted side) for a Pilot."""
    if pilot.validation_strategy_id is None:
        return {
            "deployable": None,
            "pbo": None,
            "pbo_basis": None,
            "dsr": None,
            "sharpe": None,
            "max_drawdown": None,
            "n_trials": None,
            "is_options_selling": None,
            "stress_gate_passed": None,
            "report_date": None,
            "reason": "no validated backtest for this pilot",
        }
    
    val = db_latest.get(pilot.validation_strategy_id)
    if not val:
        return {
            "deployable": None,
            "pbo": None,
            "pbo_basis": None,
            "dsr": None,
            "sharpe": None,
            "max_drawdown": None,
            "n_trials": None,
            "is_options_selling": None,
            "stress_gate_passed": None,
            "report_date": None,
            "reason": "missing",
        }
    
    return {
        "deployable": val.get("deployable"),
        "pbo": val.get("pbo"),
        # "single_trial": that pbo is the 0.0 convention, not a measurement.
        "pbo_basis": pbo_basis_of(val),
        "dsr": val.get("dsr"),
        "sharpe": val.get("sharpe"),
        "max_drawdown": val.get("max_drawdown"),
        "n_trials": val.get("n_trials"),
        "is_options_selling": val.get("is_options_selling"),
        "stress_gate_passed": val.get("stress_gate_passed"),
        "report_date": val.get("report_date"),
        "reason": None,
    }


def _realized_pnl_or_none(trade: Dict[str, Any]) -> Optional[float]:
    """The trade's finite ``realized_pnl``, or None when missing/unmeasurable."""
    raw = trade.get("realized_pnl")
    if raw is None:
        return None
    try:
        pnl = float(raw)
    except (ValueError, TypeError):
        return None
    return pnl if math.isfinite(pnl) else None


def _actual_side(trades: List[Dict[str, Any]]) -> Dict[str, Any]:
    """Return the paper-trading metrics (actual side) given a list of trades.

    The trade unit is one position ROUND TRIP, as on the Paper outcomes and
    Experiments screens: a position closed in several partial fills is one
    trade, and it is a win only if its total P&L is above zero. ``trade_count``,
    ``unmeasured_trade_count``, ``win_rate``, ``avg_realized_pnl_pct``, the
    Sharpe proxy and the sample-size floor all use that unit. The dollar total
    and the dollar drawdown use every measured close, because each one is money
    realized at its own time.

    A trade whose ``realized_pnl`` is missing/None/NaN (for a round trip: any
    part of it) is UNMEASURED: it still counts in ``trade_count`` (it is a
    closed trade) and is reported in ``unmeasured_trade_count``, but it is
    excluded from the win-rate denominator (CONSTRAINT #4 -- it used to be
    coerced to 0.0, a non-win that deflated win_rate).
    """
    # Lazy: same trade unit and Sharpe formula as the Paper outcomes panel.
    from execution.model_trade_policy import merge_round_trips
    from pilots.paper_outcomes import MIN_N, _fin, _measured_hold_days, hold_annualized_sharpe

    # Merge every row, then drop the unmeasured: a position with one unknown part
    # has an unknown result, not the result of its other parts.
    all_trips = merge_round_trips(sorted(trades, key=lambda t: str(t.get("exit_ts", ""))))
    trips = [(t, pnl) for t in all_trips if (pnl := _realized_pnl_or_none(t)) is not None]
    trade_count = len(all_trips)
    n_measured = len(trips)
    n_unmeasured = trade_count - n_measured

    if n_measured < MIN_TRADES_FOR_VERDICT:
        reason = f"insufficient sample (n={n_measured})"
        if n_unmeasured:
            reason = f"insufficient sample (n={n_measured} measured, {n_unmeasured} unmeasured)"
        return {
            "trade_count": trade_count,
            "unmeasured_trade_count": n_unmeasured,
            "win_rate": None,
            "avg_realized_pnl_pct": None,
            "realized_sharpe_proxy": None,
            "max_cumulative_drawdown_usd": None,
            "total_realized_pnl_usd": None,
            "first_exit_ts": None,
            "last_exit_ts": None,
            "reason": reason,
        }
    
    # Money: every measured close, in exit order (a partly unknown position's
    # measured closes are still realized dollars).
    measured = [(t, pnl) for t in trades if (pnl := _realized_pnl_or_none(t)) is not None]
    # If exit_ts is None for some reason, use a fallback string to avoid crash
    measured.sort(key=lambda tp: str(tp[0].get("exit_ts", "")))

    total_pnl_usd = 0.0
    cum_pnl = 0.0
    max_cum_pnl = 0.0
    max_dd_usd = 0.0
    for _, pnl in measured:
        total_pnl_usd += pnl
        cum_pnl += pnl
        if cum_pnl > max_cum_pnl:
            max_cum_pnl = cum_pnl

        dd = max_cum_pnl - cum_pnl
        if dd > max_dd_usd:
            max_dd_usd = dd

    win_rate = sum(1 for _, pnl in trips if pnl > 0) / n_measured

    round_trips = [t for t, _ in trips]
    trip_pcts = [p for p in (_fin(t.get("realized_pnl_pct")) for t in round_trips) if p is not None]
    avg_pct = sum(trip_pcts) / len(trip_pcts) if trip_pcts else None
    sharpe_proxy = None
    if len(trip_pcts) >= MIN_N["sharpe"]:
        sharpe_proxy, _ = hold_annualized_sharpe(trip_pcts, _measured_hold_days(round_trips))

    return {
        "trade_count": trade_count,
        "unmeasured_trade_count": n_unmeasured,
        "win_rate": win_rate,
        "avg_realized_pnl_pct": avg_pct,
        "realized_sharpe_proxy": sharpe_proxy,
        "max_cumulative_drawdown_usd": max_dd_usd,
        "total_realized_pnl_usd": total_pnl_usd,
        "first_exit_ts": measured[0][0].get("exit_ts"),
        "last_exit_ts": measured[-1][0].get("exit_ts"),
        "reason": None,
    }


def strategy_report_card_rows() -> List[Dict[str, Any]]:
    """Return rows for all catalog Pilots + non-Pilot buckets found in paper trades."""
    # 1. Fetch Validation
    try:
        db_latest = ValidationHistoryStore(readonly=True).get_latest_per_strategy()
    except Exception as e:
        logger.error(f"ValidationHistoryStore query failed: {e}")
        db_latest = {}
        
    # 2. Fetch Paper Trades
    sleeves_err: Optional[str] = None
    try:
        main_store = PaperAccountStore(readonly=True)
        trades = list(main_store.get_full_closed_trades(limit=5000))
    except Exception as e:
        logger.error(f"PaperAccountStore query failed: {e}")
        trades = []
        main_store = None
    if main_store is not None:
        # Paper sleeves' trades on the paper-sleeves ledger (from the switch;
        # execution/paper_sleeves_ledger.py) count toward their buckets too.
        # Read separately: an unreadable sleeves ledger withholds the sleeve
        # buckets (an undercount) but must not drop main's trades already read.
        try:
            from execution.paper_sleeves_ledger import sleeves_reader_store

            sl = sleeves_reader_store(main_engine=getattr(main_store, "engine", None))
            if sl is not None:
                trades = trades + list(sl.get_full_closed_trades(limit=5000))
        except Exception as e:
            logger.error(f"paper-sleeves ledger query failed: {e}")
            sleeves_err = SLEEVES_UNREADABLE_REASON

    # M1 blinding (operator answer 5; pilots/m1_blind.py): until M1's read is
    # frozen, a module-sleeve trip entered after M1's cutoff is left out of its
    # bucket before any stat is computed (as the experiments drawer drops it),
    # and counted per bucket. A failed check withholds every module trip.
    from pilots.m1_blind import report_card_blinding, withhold_check

    withhold, blind_info = withhold_check()
    blinded = bool(blind_info.get("blinded"))
    withheld_by_bucket: Dict[str, int] = {}

    # Group trades by normalized pilot ID
    grouped_trades: Dict[str, List[Dict[str, Any]]] = {}
    for t in trades:
        raw_id = t.get("strategy_id") or ""
        norm_id = _normalize_strategy_id(raw_id)
        if norm_id:
            if blinded and withhold(raw_id, t.get("entry_ts")):
                withheld_by_bucket[norm_id] = withheld_by_bucket.get(norm_id, 0) + 1
                grouped_trades.setdefault(norm_id, [])  # the bucket still shows, with its count
                continue
            grouped_trades.setdefault(norm_id, []).append(t)
            
    # Process Pilots
    pilots = list_pilots()
    pilot_ids = set([p.id for p in pilots])
    
    rows = []
    for p in pilots:
        pred = _predicted_side(p, db_latest)
        act = (_unavailable_actual(sleeves_err) if sleeves_err and _is_sleeve_bucket(p.id)
               else _actual_side(grouped_trades.get(p.id, [])))
        
        row = {
            "pilot_id": p.id,
            "name": p.name,
            "category": p.category,
            "is_pilot": True,
            "predicted": pred,
            "actual": act,
        }
        rows.append(row)
        
    # Process non-Pilot buckets
    for norm_id, t_list in grouped_trades.items():
        if norm_id not in pilot_ids:
            act = (_unavailable_actual(sleeves_err) if sleeves_err and _is_sleeve_bucket(norm_id)
                   else _actual_side(t_list))
            retired_name = RETIRED_OPTIONS_PILOT_NAMES.get(norm_id)
            pred = {
                "deployable": None,
                "pbo": None,
            "pbo_basis": None,
                "dsr": None,
                "sharpe": None,
                "max_drawdown": None,
                "n_trials": None,
                "is_options_selling": None,
                "stress_gate_passed": None,
                "report_date": None,
                "reason": (
                    "retired options pilot (options desk removed 2026-09)"
                    if retired_name
                    else "non-pilot bucket"
                ),
            }
            row = {
                "pilot_id": norm_id,
                "name": retired_name or norm_id,
                "category": "Retired" if retired_name else "Other",
                "is_pilot": False,
                "predicted": pred,
                "actual": act,
            }
            if blinded and _is_module_bucket(norm_id):
                row["m1_blinding"] = report_card_blinding(withheld_by_bucket.get(norm_id, 0), blind_info)
            rows.append(row)
            
    return rows


def _is_module_bucket(norm_id: str) -> bool:
    """A module-sleeve bucket (``module/<name>``, the control included)."""
    return norm_id.strip().lower().startswith("module/")
