"""
observability/trade_postmortem.py
=================================
Read-only post-mortem of closed paper trades, for the operator and the ``rh-*``
agents::

    python -m observability.trade_postmortem                 # aggregate + one line per trade
    python -m observability.trade_postmortem --trade-id 18   # one trade in full
    python -m observability.trade_postmortem --symbol TSM    # every closed TSM trade in full
    python -m observability.trade_postmortem --last 5        # the 5 most recent closes in full
    python -m observability.trade_postmortem --aggregate --json
    ... [--strategy main_pipeline | all]

What it reports, and where each piece comes from (nothing is inferred; a piece
that was never persisted is ``{"status": "unavailable", "reason": ...}``):

* Entry/exit time and price, qty, P&L, hold time, close reason:
  ``paper_closed_trades`` (``PaperAccountStore(readonly=True)``). P&L basis: since
  #1194 (2026-11-18) the stored ``realized_pnl`` is net of the ENTRY and EXIT costs
  (the closed qty's share of the position's entry fees plus the exit commission) and
  ``realized_pnl_pct`` is that P&L over the closed qty's entry notional. Trades that
  exited before that date are on the OLD basis (``realized_pnl`` net of the exit
  commission only, ``realized_pnl_pct`` the price-only return); each trade carries
  ``cost_basis`` (``"net_entry_and_exit"`` or ``"pre_2026_11_18_basis"``, by exit
  time) so the two are never silently mixed, and aggregates repeat the split under
  ``by_cost_basis``. ``pnl_pct_on_entry_notional`` is ``realized_pnl`` over entry
  price x qty (same basis as the dollar P&L and the win rate);
  ``stored_realized_pnl_pct`` is the ledger's own ``realized_pnl_pct`` (net of both
  costs on the new basis, price-only on the old one).
* Decision-time entry record: ``paper_entry_snapshots`` via the trade's
  ``entry_snapshot_id`` (``execution/trade_context.py::build_entry_context``:
  score, action, Kelly before/after the regime multiplier, HMM risk-on
  probability, macro status, ``score_components``, advisory rationale).
  Trades opened before those snapshots existed (2026-10-09) have none.
* Decision-time exit record: ``paper_closed_trades.exit_context_json``
  (``build_exit_context``), plus the fill's distance from the decision price.
* Regime at entry and at exit: from the decision records above, and from the
  newest ``OUTPUT_DIR/history/state_snapshot_<UTC>.json`` written AT OR BEFORE
  the event (never after it), with its age; older than
  ``MAX_SNAPSHOT_AGE_HOURS`` counts as unavailable.
* MFE/MAE: no table stores them per paper trade. The daemon logs
  ``{"metric": "post_trade_evaluation", ...}`` (``EvaluationEngine.
  calculate_edge_ratio``: daily High/Low over the calendar days from the entry
  day to the exit day inclusive, so the extremes can come from before the entry
  fill or after the exit fill on those two days) for each closed
  ``TransactionsStore`` trade every cycle; it is joined on symbol, entry price,
  entry date and exit date, and must have been measured in the trade's
  direction (a short needs a ``"side": "short"`` record; records without a
  side were long-only). Records carrying ``"bars"`` (the calendar-day window)
  supersede older ones for the same key. The daemon re-logs the same trade
  every cycle; values within ``_EXCURSION_REL_TOL``/``_EXCURSION_ABS_TOL`` of
  each other are the same measurement. When the retained records genuinely
  differ (re-adjusted bars, a partial exit-day bar), the newest measured one is
  used and the report says the logged values varied, with their range. Only
  the retained logs can be compared: drift that rotated out is not visible.
  No match -> unavailable.
* Entry-day clump: how many entries (every closed trade in scope, excluded ones
  included, plus still-open positions) share the trade's entry date in
  US/Eastern (the trade itself always counts) — the batching diagnosed in
  ``docs/known_issues/paper_pipeline_losses_regime_flip_entries_2026_11.md``.

Exclusions follow ``scripts/feature_freeze_status.py::EXCLUDED_TRADES``: an
excluded trade is shown, labelled with its reason, and left out of every
aggregate. Helpers are reused from that script rather than re-implemented.

It never writes anything and never touches the network.
"""
from __future__ import annotations

import argparse
import json
import logging
import math
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

from scripts.feature_freeze_status import (
    PIPELINE_STRATEGY_ID,
    _ET,
    _UNAVAILABLE,
    _exclusion_reason,
    _finite,
    _hold_days,
    _merged_round_trip_keys,
    _parse_ts,
)
from shared.trade_side import normalize_trade_side

logger = logging.getLogger(__name__)

MAX_SNAPSHOT_AGE_HOURS = 72.0  # covers a weekend; older snapshots are "unavailable"
_SNAPSHOT_RE = re.compile(r"^state_snapshot_(\d{8}T\d{6}Z)\.json$")
_MFE_MARKER = '"metric": "post_trade_evaluation"'
_PRICE_REL_TOL = 1e-6
# MFE/MAE are fractions of the entry price, shown to 0.1 percentage point
# (0.001). Two logged values closer than abs 1e-6 (1/1000 of the displayed
# precision) or rel 1e-4 are float noise / re-serialization of one
# measurement; any real drift (a dividend re-adjustment moves the bars by a
# yield-sized factor, >= ~1e-3 relative; a partial exit-day bar moves the
# extreme by a price tick or more) is far larger and is reported as variation.
_EXCURSION_ABS_TOL = 1e-6
_EXCURSION_REL_TOL = 1e-4
_LOG_NAMES = ("investyo.log", "investyo.log.1", "investyo.log.2", "investyo.log.3",
              "investyo.log.4", "investyo.log.5")


def _unavailable(reason: str) -> Dict[str, Any]:
    return {"status": _UNAVAILABLE, "reason": reason}


def _load_json_text(raw: Any) -> Optional[Dict[str, Any]]:
    if not raw:
        return None
    if isinstance(raw, dict):
        return raw
    try:
        out = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return out if isinstance(out, dict) else None


# --------------------------------------------------------------------------
# History snapshots (regime)
# --------------------------------------------------------------------------

def list_history_snapshots(history_dir: Path) -> List[Tuple[datetime, Path]]:
    """``(utc timestamp from the filename, path)`` sorted ascending. Missing dir -> []."""
    out: List[Tuple[datetime, Path]] = []
    try:
        names = list(history_dir.iterdir())
    except OSError:
        return []
    for p in names:
        m = _SNAPSHOT_RE.match(p.name)
        if not m:
            continue
        try:
            ts = datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=timezone.utc)
        except ValueError:
            continue
        out.append((ts, p))
    out.sort(key=lambda t: t[0])
    return out


class SnapshotRegimeReader:
    """Regime fields of the newest snapshot at or before an instant (cached reads)."""

    def __init__(self, snapshots: Sequence[Tuple[datetime, Path]],
                 max_age_hours: float = MAX_SNAPSHOT_AGE_HOURS):
        self._snaps = list(snapshots)
        self._max_age = timedelta(hours=max_age_hours)
        self._cache: Dict[Path, Optional[Dict[str, Any]]] = {}

    def _read(self, path: Path) -> Optional[Dict[str, Any]]:
        if path not in self._cache:
            try:
                d = json.loads(path.read_text(encoding="utf-8"))
                self._cache[path] = d if isinstance(d, dict) else None
            except (OSError, ValueError):
                self._cache[path] = None
        return self._cache[path]

    def at(self, when: Optional[datetime], symbol: Optional[str] = None) -> Dict[str, Any]:
        if when is None:
            return _unavailable("event timestamp missing")
        if not self._snaps:
            return _unavailable("no OUTPUT_DIR/history/state_snapshot_*.json files")
        prior = [s for s in self._snaps if s[0] <= when]
        if not prior:
            return _unavailable("no history snapshot at or before the event")
        ts, path = prior[-1]
        age = when - ts
        if age > self._max_age:
            return _unavailable(
                f"newest prior snapshot {ts.isoformat()} is {age.total_seconds() / 3600:.1f}h "
                f"older than the event (limit {self._max_age.total_seconds() / 3600:.0f}h)")
        d = self._read(path)
        if d is None:
            return _unavailable(f"snapshot {path.name} unreadable")
        out: Dict[str, Any] = {
            "status": "ok",
            "source": f"history/{path.name}",
            "snapshot_ts": ts.isoformat(),
            "snapshot_age_hours": age.total_seconds() / 3600.0,
            "hmm_regime_state": d.get("hmm_regime_state"),
            "hmm_risk_on_probability": _finite(d.get("hmm_risk_on_probability")),
            "market_regime": d.get("market_regime"),
            "macro_kill_switch": d.get("macro_kill_switch"),
        }
        if symbol:
            row = next((s for s in (d.get("signals") or [])
                        if isinstance(s, dict) and str(s.get("symbol", "")).upper() == symbol), None)
            out["symbol_signal"] = None if row is None else {
                k: row.get(k) for k in ("action", "score", "kelly_target", "macro_status",
                                        "hmm_risk_on", "advisory_action", "price")}
        return out


# --------------------------------------------------------------------------
# MFE / MAE from the daemon log's post_trade_evaluation records
# --------------------------------------------------------------------------

def parse_post_trade_evaluations(lines: Iterable[str]) -> List[Dict[str, Any]]:
    """Every ``post_trade_evaluation`` JSON payload in ``lines`` (bad ones skipped)."""
    out: List[Dict[str, Any]] = []
    for line in lines:
        if _MFE_MARKER not in line:
            continue
        start = line.find("{")
        if start < 0:
            continue
        try:
            payload = json.loads(line[start:].strip())
        except ValueError:
            continue
        if isinstance(payload, dict) and payload.get("metric") == "post_trade_evaluation":
            out.append(payload)
    return out


def read_post_trade_evaluations(log_dir: Optional[Path]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """Payloads from the daemon log and its rotations, OLDEST FIRST, plus the files read.

    ``RotatingFileHandler`` keeps the newest backup in ``investyo.log.1`` and
    the oldest in the highest suffix, so the rotations are read from the
    highest suffix down and ``investyo.log`` last: the payload list is then in
    logging order and its last element is the newest record. The files-read
    list keeps ``_LOG_NAMES`` order.
    """
    if log_dir is None:
        return [], []
    payloads: List[Dict[str, Any]] = []
    read: List[str] = []
    for name in reversed(_LOG_NAMES):
        p = log_dir / name
        try:
            with p.open("r", encoding="utf-8", errors="replace") as fh:
                payloads.extend(parse_post_trade_evaluations(fh))
            read.append(name)
        except OSError:
            continue
    read.reverse()
    return payloads, read


def _ledger_date(value: Any) -> Optional[str]:
    """Calendar date in the convention the log uses.

    ``calculate_edge_ratio`` logs ``str(pd.to_datetime(ts).tz_localize(None).date())``
    of the TransactionsStore timestamps, which (like ``paper_closed_trades``) are
    stored naive UTC; the bridge copies the paper trade's timestamps verbatim. So
    the matching key is the UTC calendar date of the paper trade's timestamp.
    """
    ts = _parse_ts(value)  # naive -> UTC, aware -> converted to UTC
    return ts.date().isoformat() if ts else None


def _trade_side(value: Any) -> Optional[str]:
    """``long``/``short`` from a paper (BUY/SELL) or ledger (long/short/sell_short) side.

    None when unknown or not supplied; thin wrapper over the shared vocabulary in
    ``shared/trade_side.py`` (also used by ``EvaluationEngine``) so the two cannot drift.
    """
    return normalize_trade_side(value)


def _same_excursion_value(a: Any, b: Any) -> bool:
    """Equal within the excursion tolerance; two missing values are equal, one is not."""
    fa, fb = _finite(a), _finite(b)
    if fa is None or fb is None:
        return fa is None and fb is None
    return math.isclose(fa, fb, rel_tol=_EXCURSION_REL_TOL, abs_tol=_EXCURSION_ABS_TOL)


def _value_range(records: Sequence[Dict[str, Any]], key: str) -> Optional[List[float]]:
    vals = [v for v in (_finite(r.get(key)) for r in records) if v is not None]
    return [min(vals), max(vals)] if vals else None


def match_excursion(trade: Dict[str, Any], payloads: Sequence[Dict[str, Any]],
                    log_files: Sequence[str]) -> Dict[str, Any]:
    """MFE/MAE for one trade from logged payloads, or an honest unavailable.

    The records measure the ``TransactionsStore`` trade the paper trade was
    bridged into, so the trade must be ``bridge_status == "bridged"``. A record
    matches only on symbol AND entry price AND UTC entry/exit dates; records
    logged before the symbol was added to the payload never match.

    ``payloads`` must be in logging order (``read_post_trade_evaluations``):
    when the matching records disagree beyond the excursion tolerance, the
    LAST (newest) measured one is reported, with ``logged_values_varied`` and
    the MFE/MAE ranges across the matching records, never a silent pick.
    """
    if not log_files:
        return _unavailable("daemon log not found; MFE/MAE are not stored in any table")
    if str(trade.get("bridge_status") or "") != "bridged":
        return _unavailable(
            f"paper trade not bridged into the TransactionsStore ledger "
            f"(bridge_status={trade.get('bridge_status')!r}); post_trade_evaluation "
            "records measure that ledger's trades")
    sym = str(trade.get("symbol") or "").upper()
    e_date, x_date = _ledger_date(trade.get("entry_ts")), _ledger_date(trade.get("exit_ts"))
    price = _finite(trade.get("entry_price"))
    if not sym or e_date is None or x_date is None or price is None or price <= 0:
        return _unavailable("trade has no symbol, entry/exit timestamp or entry price to join on")
    tol = _PRICE_REL_TOL * max(1.0, abs(price))
    hits, unlabelled = [], 0
    for p in payloads:
        pp = _finite(p.get("trade_entry_price"))
        if not (pp is not None and abs(pp - price) <= tol
                and p.get("entry_date") == e_date and p.get("exit_date") == x_date):
            continue
        rec_sym = str(p.get("symbol") or "").upper()
        if not rec_sym:
            unlabelled += 1  # pre-symbol record: could be any symbol, never matched
        elif rec_sym == sym:
            hits.append(p)
    if not hits:
        extra = (f"; {unlabelled} older record(s) with this price and these dates carry no "
                 "symbol and are not matched") if unlabelled else ""
        return _unavailable(
            "no symbol-labelled post_trade_evaluation record in the retained daemon logs for "
            "this symbol/entry price/entry date/exit date (MFE/MAE are not stored in any "
            "table)" + extra)
    trade_side = _trade_side(trade.get("side"))
    if trade_side is None:
        return _unavailable(f"trade side {trade.get('side')!r} not recognized; MFE/MAE direction "
                            "unknown")
    # A record without "side" predates side-aware excursions and was long-only.
    sided = [p for p in hits if (_trade_side(p.get("side")) or "long") == trade_side]
    if not sided:
        return _unavailable(
            f"matching post_trade_evaluation record(s) measured a "
            f"{'long' if trade_side == 'short' else 'short'} excursion; this trade is "
            f"{trade_side} (MFE/MAE would be swapped)")
    hits = sided
    # Records carrying "bars" use the calendar-day window (entry day .. exit day
    # inclusive); older ones dropped the entry-day bar. The newer method wins.
    windowed = [p for p in hits if "bars" in p]
    legacy_window = not windowed
    if windowed:
        hits = windowed
    # The newest record that measured anything (a null record is a cycle whose
    # bar fetch failed, not a newer measurement).
    measured = [p for p in hits
                if _finite(p.get("mfe")) is not None or _finite(p.get("mae")) is not None]
    if not measured:
        return _unavailable("matched post_trade_evaluation record has null MFE and MAE")
    chosen = measured[-1]
    mfe, mae = _finite(chosen.get("mfe")), _finite(chosen.get("mae"))
    varied = any(not (_same_excursion_value(p.get("mfe"), chosen.get("mfe"))
                      and _same_excursion_value(p.get("mae"), chosen.get("mae")))
                 for p in measured)
    if legacy_window:
        window = ("older record: daily High/Low from the first bar after the entry timestamp "
                  "through the exit day, i.e. the entry-day bar was left out")
    elif chosen.get("bars") == "intraday":
        window = "intraday High/Low between the entry and exit timestamps"
    else:
        window = ("daily High/Low over the calendar days from the entry day to the exit day "
                  "inclusive; extremes on those two days can fall before the entry fill or "
                  "after the exit fill")
    variation = ""
    out_extra: Dict[str, Any] = {"logged_values_varied": varied}
    if varied:
        mfe_range, mae_range = _value_range(measured, "mfe"), _value_range(measured, "mae")
        out_extra["mfe_range_pct"] = mfe_range
        out_extra["mae_range_pct"] = mae_range
        variation = (f"; the {len(measured)} measured records of this trade varied (MFE "
                     f"{_range_text(mfe_range)}, MAE {_range_text(mae_range)}), so the newest "
                     "is shown")
    return {
        "status": "ok",
        "source": ("daemon log post_trade_evaluation for the TransactionsStore trade this paper "
                   "trade was bridged into (EvaluationEngine.calculate_edge_ratio via "
                   f"pipeline/advisory_inputs.py, {window}; {trade_side} excursion relative to "
                   f"entry price; joined on symbol, entry price and UTC dates{variation})"),
        "side": trade_side,
        "window": "legacy" if legacy_window else (chosen.get("bars") or "daily"),
        "mfe_pct": mfe,
        "mae_pct": mae,
        "n_log_records": len(hits),
        **out_extra,
    }


def _range_text(r: Optional[List[float]]) -> str:
    if r is None:
        return "n/a"
    return f"{r[0]:.4%} to {r[1]:.4%}"


# --------------------------------------------------------------------------
# Decision records
# --------------------------------------------------------------------------

_ENTRY_KEYS = ("action_signal", "score", "kelly_target_row", "kelly_target_pre_regime",
               "kelly_target_post_regime", "regime_multiplier", "effective_weight",
               "sizing_source", "sizing_binding_constraint", "price_at_decision",
               "equity_at_decision", "macro_status", "hmm_regime_state",
               "hmm_risk_on_probability", "forecast_30", "forecast_30_is_fallback",
               "garch_vol", "dual_momentum_signal", "advisory_action",
               "advisory_conviction_same_cycle", "context_status", "score_components",
               "macro_inputs")
_EXIT_KEYS = ("exit_signal", "score", "price_at_decision", "macro_status", "hmm_regime_state",
              "hmm_risk_on_probability", "regime_multiplier", "kelly_target_row",
              "dual_momentum_signal", "advisory_action", "held_qty", "context_status",
              "actionable_advice", "macro_inputs")


def entry_record(snapshot: Optional[Dict[str, Any]], snapshot_id: Optional[str]) -> Dict[str, Any]:
    if not snapshot_id:
        return _unavailable("trade has no entry_snapshot_id (opened before paper_entry_snapshots "
                            "recorded pipeline entries, or not a pipeline entry)")
    if snapshot is None:
        return _unavailable(f"entry snapshot {snapshot_id} not found in paper_entry_snapshots")
    ki = _load_json_text(snapshot.get("key_indicators_json")) or {}
    out: Dict[str, Any] = {
        "status": "ok",
        "source": "paper_entry_snapshots",
        "snapshot_id": snapshot_id,
        "provenance_tag": snapshot.get("provenance_tag"),
        "signal_score": _finite(snapshot.get("signal_score")),
        "macro_regime": snapshot.get("macro_regime"),
        "decision_rationale": snapshot.get("decision_rationale"),
        "key_indicators_present": bool(ki),
    }
    for k in _ENTRY_KEYS:
        out[k] = ki.get(k)
    return out


def exit_record(trade: Dict[str, Any]) -> Dict[str, Any]:
    ctx = _load_json_text(trade.get("exit_context_json"))
    if ctx is None:
        return _unavailable("no exit_context_json (manual/flatten close, or a close before "
                            "exit context was recorded)")
    out: Dict[str, Any] = {"status": "ok", "source": "paper_closed_trades.exit_context_json"}
    for k in _EXIT_KEYS:
        out[k] = ctx.get(k)
    dec, fill = _finite(ctx.get("price_at_decision")), _finite(trade.get("exit_price"))
    out["exit_fill_vs_decision_pct"] = (
        (fill - dec) / dec if dec is not None and dec > 0 and fill is not None else None)
    return out


# --------------------------------------------------------------------------
# Per-trade and aggregate assembly (pure)
# --------------------------------------------------------------------------

def entry_day_et(trade: Dict[str, Any]) -> Optional[str]:
    ts = _parse_ts(trade.get("entry_ts"))
    return ts.astimezone(_ET).date().isoformat() if ts else None


def entry_day_counts(scoped_closed: Sequence[Dict[str, Any]],
                     open_rows: Sequence[Dict[str, Any]]) -> Dict[str, int]:
    """Entries per ET date: every closed trade in scope plus still-open positions.

    Excluded trades are counted too: the clump describes how many entries were
    made that day, and an excluded trade's own row must count itself (counting
    only non-excluded rows reported an excluded trade's clump without it).
    Exclusion only keeps a trade out of the P&L aggregates.

    One entry is counted once: the partial closes of one position (merged
    into one round trip, ``execution.model_trade_policy.merge_round_trips``)
    and the still-open remainder of a partially closed position are the same
    entry as its closes.
    """
    from execution.model_trade_policy import is_partial_close, merge_round_trips

    closed = merge_round_trips(list(scoped_closed), strategy_key="strategy_id", qty_key="qty")
    partial_entries = {
        (str(r.get("symbol") or "").upper(), _parse_ts(r.get("entry_ts")))
        for r in scoped_closed if is_partial_close(r) and _parse_ts(r.get("entry_ts")) is not None
    }
    still_open = [
        r for r in open_rows
        if (str(r.get("symbol") or "").upper(), _parse_ts(r.get("entry_ts"))) not in partial_entries
    ]
    counts: Dict[str, int] = defaultdict(int)
    for r in list(closed) + still_open:
        d = entry_day_et(r)
        if d:
            counts[d] += 1
    return dict(counts)


#: #1194 (2026-11-18): ``realized_pnl`` / ``realized_pnl_pct`` became net of entry
#: AND exit costs. Exits before this instant (UTC) are on the old basis.
COST_BASIS_CUTOFF = datetime(2026, 11, 18, tzinfo=timezone.utc)
COST_BASIS_NEW = "net_entry_and_exit"
COST_BASIS_OLD = "pre_2026_11_18_basis"


def cost_basis(trade: Dict[str, Any]) -> str:
    """Which cost basis the trade's stored P&L is on, by its exit time.
    ``"unavailable"`` when the exit time is missing/unparseable (never guessed)."""
    exit_ts = _parse_ts(trade.get("exit_ts"))
    if exit_ts is None:
        return _UNAVAILABLE
    return COST_BASIS_NEW if exit_ts >= COST_BASIS_CUTOFF else COST_BASIS_OLD


def pnl_pct_on_entry_notional(trade: Dict[str, Any]) -> Optional[float]:
    """``realized_pnl / (entry_price * qty)``: the stored P&L as a fraction of
    entry notional, so it shares a basis with the dollar P&L and the win rate
    (net of entry and exit costs for exits from 2026-11-18, exit cost only
    before; see :func:`cost_basis`). None when any input is missing or the
    notional is below 1e-12 (never a fabricated 0.0)."""
    pnl, px, qty = (_finite(trade.get("realized_pnl")), _finite(trade.get("entry_price")),
                    _finite(trade.get("qty")))
    if pnl is None or px is None or qty is None:
        return None
    notional = abs(px * qty)
    if notional < 1e-12:
        return None
    return pnl / notional


_NO_REASON: Any = object()


def build_trade(trade: Dict[str, Any], *, entry_snapshot: Optional[Dict[str, Any]],
                regimes: SnapshotRegimeReader, payloads: Sequence[Dict[str, Any]],
                log_files: Sequence[str], day_counts: Dict[str, int],
                exclusion_reason: Any = _NO_REASON) -> Dict[str, Any]:
    """One closed-trade row's report. ``exclusion_reason``: the caller's
    round-trip reason (:func:`exclusion_reasons`); omitted = this row's own
    ``EXCLUDED_TRADES`` match only."""
    sym = str(trade.get("symbol") or "").upper()
    entry_ts, exit_ts = _parse_ts(trade.get("entry_ts")), _parse_ts(trade.get("exit_ts"))
    reason = _exclusion_reason(trade) if exclusion_reason is _NO_REASON else exclusion_reason
    day = entry_day_et(trade)
    ent = entry_record(entry_snapshot, trade.get("entry_snapshot_id"))
    ext = exit_record(trade)
    return {
        "trade_id": trade.get("trade_id"),
        "symbol": sym,
        "strategy_id": trade.get("strategy_id"),
        "side": trade.get("side"),
        "qty": _finite(trade.get("qty")),
        "entry_ts": entry_ts.isoformat() if entry_ts else None,
        "entry_price": _finite(trade.get("entry_price")),
        "exit_ts": exit_ts.isoformat() if exit_ts else None,
        "exit_price": _finite(trade.get("exit_price")),
        "commission": _finite(trade.get("commission")),
        # Stored P&L: net of entry AND exit costs for exits from 2026-11-18
        # (#1194); net of the exit commission only before. See cost_basis.
        "realized_pnl": _finite(trade.get("realized_pnl")),
        "cost_basis": cost_basis(trade),
        # Same basis as realized_pnl, over entry notional.
        "pnl_pct_on_entry_notional": pnl_pct_on_entry_notional(trade),
        # The ledger's own realized_pnl_pct: net of entry and exit costs for
        # exits from 2026-11-18, the price-only return before.
        "stored_realized_pnl_pct": _finite(trade.get("realized_pnl_pct")),
        "hold_days": _hold_days(trade),
        "close_reason": (str(trade.get("close_reason") or "").strip() or _UNAVAILABLE),
        "excluded": reason is not None,
        "exclusion_reason": reason,
        "entry_day_et": day,
        "entries_same_day": day_counts.get(day) if day else None,
        "entry_decision": ent,
        "exit_decision": ext,
        "regime": {
            "at_entry_decision": (
                {"macro_status": ent.get("macro_status"),
                 "hmm_risk_on_probability": _finite(ent.get("hmm_risk_on_probability")),
                 "hmm_regime_state": ent.get("hmm_regime_state")}
                if ent.get("status") == "ok" else ent),
            "at_exit_decision": (
                {"macro_status": ext.get("macro_status"),
                 "hmm_risk_on_probability": _finite(ext.get("hmm_risk_on_probability")),
                 "hmm_regime_state": ext.get("hmm_regime_state")}
                if ext.get("status") == "ok" else ext),
            "at_entry_snapshot": regimes.at(entry_ts, sym),
            "at_exit_snapshot": regimes.at(exit_ts, sym),
        },
        "excursion": match_excursion(trade, payloads, log_files),
    }


def _group_stats(rows: Sequence[Dict[str, Any]]) -> Dict[str, Any]:
    """P&L, win rate and ``mean_pnl_pct_on_entry_notional`` share one basis (the
    stored P&L; see ``cost_basis`` for what it is net of before/after
    2026-11-18); ``mean_stored_realized_pnl_pct`` is the ledger's own pct,
    reported separately. Callers mixing both bases should group by
    ``cost_basis`` (``aggregate`` does)."""
    pnls = [r["realized_pnl"] for r in rows if r.get("realized_pnl") is not None]
    net_pcts = [r["pnl_pct_on_entry_notional"] for r in rows
                if r.get("pnl_pct_on_entry_notional") is not None]
    px_pcts = [r["stored_realized_pnl_pct"] for r in rows if r.get("stored_realized_pnl_pct") is not None]
    return {
        "n": len(rows),
        "n_with_pnl": len(pnls),
        "total_pnl": sum(pnls) if pnls else None,
        "mean_pnl": (sum(pnls) / len(pnls)) if pnls else None,
        "win_rate": (sum(1 for p in pnls if p > 0) / len(pnls)) if pnls else None,
        "n_with_pnl_pct": len(net_pcts),
        "mean_pnl_pct_on_entry_notional": (sum(net_pcts) / len(net_pcts)) if net_pcts else None,
        "mean_stored_realized_pnl_pct": (sum(px_pcts) / len(px_pcts)) if px_pcts else None,
    }


def _by(rows: Sequence[Dict[str, Any]], key) -> Dict[str, Dict[str, Any]]:
    groups: Dict[str, List[Dict[str, Any]]] = defaultdict(list)
    for r in rows:
        k = key(r)
        groups[_UNAVAILABLE if k in (None, "") else str(k)].append(r)
    return {k: _group_stats(v) for k, v in sorted(groups.items())}


def _hmm_bucket(prob: Any) -> Optional[str]:
    p = _finite(prob)
    if p is None:
        return None
    return "risk_on>=0.5" if p >= 0.5 else "risk_on<0.5"


OPTION_EXCLUSION = ("option contract: never model evidence (the freeze count and Kelly "
                    "drop it)")


def exclusion_reasons(scoped: Sequence[Dict[str, Any]]) -> Dict[int, Optional[str]]:
    """``id(row) -> reason`` for every row in ``scoped``: a main_pipeline
    option contract is left out (as the freeze count and Kelly leave it out),
    and an operator exclusion covers the whole position round trip
    (``scripts/feature_freeze_status.py::_round_trip_exclusion_reason``'s
    rule). Other strategies keep their own row's ``EXCLUDED_TRADES`` match."""
    from execution.model_trade_policy import _is_option_symbol

    out: Dict[int, Optional[str]] = {}
    own = [t for t in scoped if t.get("strategy_id") == PIPELINE_STRATEGY_ID
           and not _is_option_symbol(t.get("symbol"))]
    keys = _merged_round_trip_keys(own)
    direct = [_exclusion_reason(t) for t in own]
    by_key: Dict[tuple, str] = {}
    for k, r in zip(keys, direct):
        if k is not None and r is not None:
            by_key.setdefault(k, r)
    for t, k, r in zip(own, keys, direct):
        out[id(t)] = r if r is not None else (
            f"{by_key[k]} (same position round trip)" if k is not None and k in by_key else None)
    for t in scoped:
        if id(t) in out:
            continue
        if t.get("strategy_id") == PIPELINE_STRATEGY_ID and _is_option_symbol(t.get("symbol")):
            out[id(t)] = OPTION_EXCLUSION
        else:
            out[id(t)] = _exclusion_reason(t)
    return out


def round_trip_groups(scoped: Sequence[Dict[str, Any]]) -> List[Tuple[Tuple[Any, ...], Dict[str, Any]]]:
    """``(trade_ids in exit order, merged row)`` for each position round trip
    of more than one closed row (``merge_round_trips``: the freeze count's
    one-trade-per-round-trip rule)."""
    from execution.model_trade_policy import merge_round_trips

    merged = merge_round_trips(list(scoped), strategy_key="strategy_id", qty_key="qty")
    return [(tuple(m["round_trip_trade_ids"]), m) for m in merged
            if int(m.get("round_trip_rows") or 1) > 1 and m.get("round_trip_trade_ids")]


def _collapse_round_trips(trades: Sequence[Dict[str, Any]],
                          groups: Sequence[Tuple[Tuple[Any, ...], Dict[str, Any]]]) -> List[Dict[str, Any]]:
    """``trades`` (built rows) with each multi-row round trip as ONE row: the
    last close's view, with summed P&L, P&L % on the round trip's entry
    notional and the merged ledger pct."""
    if not groups:
        return list(trades)
    by_id = {t["trade_id"]: t for t in trades}
    member_of: Dict[Any, Tuple[Tuple[Any, ...], Dict[str, Any]]] = {}
    for ids, merged in groups:
        if all(i in by_id for i in ids):
            for i in ids:
                member_of[i] = (ids, merged)
    out: List[Dict[str, Any]] = []
    done: set = set()
    for t in trades:
        g = member_of.get(t["trade_id"])
        if g is None:
            out.append(t)
            continue
        ids, merged = g
        if ids in done:
            continue
        done.add(ids)
        members = [by_id[i] for i in ids]
        row = dict(by_id[ids[-1]])  # the last close: exit, close reason, hold, cost basis
        row.update({
            "qty": _finite(merged.get("qty")),
            "entry_price": _finite(merged.get("entry_price")),
            "exit_price": _finite(merged.get("exit_price")),
            "realized_pnl": _finite(merged.get("realized_pnl")),
            "pnl_pct_on_entry_notional": pnl_pct_on_entry_notional(merged),
            "stored_realized_pnl_pct": _finite(merged.get("realized_pnl_pct")),
            "round_trip_trade_ids": list(ids),
        })
        if not row["excluded"] and any(m["excluded"] for m in members):
            first = next(m for m in members if m["excluded"])
            row["excluded"], row["exclusion_reason"] = True, first["exclusion_reason"]
        out.append(row)
    return out


def aggregate(trades: Sequence[Dict[str, Any]],
              round_trips: Sequence[Tuple[Tuple[Any, ...], Dict[str, Any]]] = ()) -> Dict[str, Any]:
    """Aggregates over non-excluded trades, ONE per position round trip
    (``round_trips``: :func:`round_trip_groups`); excluded ones are only listed."""
    counted = [t for t in _collapse_round_trips(trades, round_trips) if not t["excluded"]]
    snap_state = (lambda t: t["regime"]["at_entry_snapshot"].get("hmm_regime_state")
                  if t["regime"]["at_entry_snapshot"].get("status") == "ok" else None)
    ent = (lambda t: t["entry_decision"] if t["entry_decision"].get("status") == "ok" else {})
    return {
        "overall": _group_stats(counted),
        "by_cost_basis": _by(counted, lambda t: t.get("cost_basis")),
        "by_close_reason": _by(counted, lambda t: t["close_reason"]),
        "by_entry_day_et": _by(counted, lambda t: t["entry_day_et"]),
        "by_regime_at_entry_decision_macro_status": _by(
            counted, lambda t: ent(t).get("macro_status")),
        "by_regime_at_entry_decision_hmm_risk_on": _by(
            counted, lambda t: _hmm_bucket(ent(t).get("hmm_risk_on_probability"))),
        "by_regime_at_entry_snapshot_hmm_state": _by(counted, snap_state),
        "excluded_trades": [
            {"trade_id": t["trade_id"], "symbol": t["symbol"], "reason": t["exclusion_reason"]}
            for t in trades if t["excluded"]],
        "notes": [
            ("Excluded trades (scripts/feature_freeze_status.py::EXCLUDED_TRADES, per position "
             "round trip) and main_pipeline option contracts are not aggregated."),
            ("One trade per position round trip: the partial closes of one position are "
             "aggregated as one trade (the freeze count's rule); the trade list shows each close."),
            ("P&L basis: total/mean P&L, win rate and mean % are the stored realized_pnl, "
             "net of entry AND exit costs for trades that exited on or after 2026-11-18 (#1194) "
             "and net of the exit commission only before it; mean % = P&L / (entry price x qty). "
             "stored_realized_pnl_pct is the ledger's own pct: net of both costs on the new basis, "
             "the price-only return on the old one. Every trade carries cost_basis and "
             "by_cost_basis splits the two so they are not read as one population."),
            "'unavailable' buckets hold trades whose source record was never persisted.",
            ("Small, clustered samples: see docs/known_issues/"
             "paper_pipeline_losses_regime_flip_entries_2026_11.md before reading these as rates."),
        ],
    }


def select_trades(closed: Sequence[Dict[str, Any]], *, strategy: str,
                  trade_id: Optional[int] = None, symbol: Optional[str] = None,
                  last: Optional[int] = None) -> List[Dict[str, Any]]:
    rows = [t for t in closed if strategy == "all" or t.get("strategy_id") == strategy]
    rows.sort(key=lambda t: (_parse_ts(t.get("exit_ts")) or datetime.min.replace(tzinfo=timezone.utc)),
              reverse=True)
    if trade_id is not None:
        rows = [t for t in rows if t.get("trade_id") == trade_id]
    if symbol:
        rows = [t for t in rows if str(t.get("symbol") or "").upper() == symbol.upper()]
    if last is not None:
        rows = rows[:max(0, last)]
    return rows


# --------------------------------------------------------------------------
# I/O
# --------------------------------------------------------------------------

def _read_open_rows(store: Any, strategy: str) -> Tuple[List[Dict[str, Any]], Optional[str]]:
    """Open positions for the entry-day clump count (database only, no marking).

    Returns ``(rows, note)``; ``note`` explains why open rows are missing, so the
    report can say the clump counts are closed-trade-only instead of hiding it.
    """
    if strategy != PIPELINE_STRATEGY_ID:
        return [], (f"open positions are only read for {PIPELINE_STRATEGY_ID}; "
                    "entries_same_day counts closed trades only")
    try:
        from scripts.feature_freeze_status import _read_open_pipeline_rows
        return _read_open_pipeline_rows(store), None
    except Exception as exc:  # noqa: BLE001 -- clump count degrades to closed-only, reported
        logger.debug("open position read failed: %s", exc)
        return [], (f"open position read failed ({type(exc).__name__}: {exc}); "
                    "entries_same_day counts closed trades only")


def collect(*, strategy: str = PIPELINE_STRATEGY_ID, trade_id: Optional[int] = None,
            symbol: Optional[str] = None, last: Optional[int] = None,
            db_url: Optional[str] = None, output_dir: Optional[Path] = None,
            log_dir: Optional[Path] = None, store: Any = None) -> Dict[str, Any]:
    """Read everything (read-only) and build the report."""
    if output_dir is None or log_dir is None:
        from settings import settings
        output_dir = Path(settings.OUTPUT_DIR) if output_dir is None else output_dir
        log_dir = Path(settings.LOCAL_DATA_ROOT) / "logs" if log_dir is None else log_dir
    if store is None:
        from data.paper_account_store import PaperAccountStore
        store = PaperAccountStore(db_url, readonly=True)
    closed = store.get_full_closed_trades(limit=1_000_000)
    scoped = [t for t in closed if strategy == "all" or t.get("strategy_id") == strategy]
    notes: Dict[str, Any] = {}
    open_rows, open_note = _read_open_rows(store, strategy)
    if open_note:
        notes["open_rows_unavailable"] = open_note
    if any(t.get("unverified_markers_unreadable") for t in scoped):
        # Unverified-close markers unreadable: disclosed, never a silent count.
        notes["exclusions_unreadable"] = ("unverified-close markers (paper_trade_exclusions) could "
                                          "not be read; unverified closes may be included")
    day_counts = entry_day_counts(scoped, open_rows)
    reasons = exclusion_reasons(scoped)
    groups = round_trip_groups(scoped)
    regimes = SnapshotRegimeReader(list_history_snapshots(Path(output_dir) / "history"))
    payloads, log_files = read_post_trade_evaluations(log_dir)
    snapshot_errors: Dict[str, str] = {}

    def _build(t: Dict[str, Any]) -> Dict[str, Any]:
        snap, err = None, None
        sid = t.get("entry_snapshot_id")
        if sid:
            try:
                snap = store.get_entry_snapshot(sid)
            except Exception as exc:  # noqa: BLE001 -- one bad row never sinks the report
                logger.debug("entry snapshot read failed for %s: %s", sid, exc)
                err = f"{type(exc).__name__}: {exc}"
                snapshot_errors[str(t.get("trade_id"))] = err
        built = build_trade(t, entry_snapshot=snap, regimes=regimes, payloads=payloads,
                            log_files=log_files, day_counts=day_counts,
                            exclusion_reason=reasons.get(id(t)))
        if err is not None:
            built["entry_decision"] = _unavailable(f"entry snapshot {sid} read failed ({err})")
            built["regime"]["at_entry_decision"] = built["entry_decision"]
        return built

    ordered = select_trades(scoped, strategy="all")  # newest exit first
    all_built = [_build(t) for t in ordered]
    chosen = {id(t) for t in select_trades(ordered, strategy="all", trade_id=trade_id,
                                           symbol=symbol, last=last)}
    selected = [b for t, b in zip(ordered, all_built) if id(t) in chosen]
    detailed = trade_id is not None or symbol is not None or last is not None
    if snapshot_errors:
        notes["entry_snapshots_unavailable"] = {
            "reason": "entry snapshot read failed for these trade ids",
            "trade_ids": snapshot_errors,
        }
    return {
        "notes": notes,
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "strategy": strategy,
        "n_closed_trades_in_scope": len(scoped),
        # Position round trips (partial closes of one position merged), the
        # unit the aggregate counts.
        "n_round_trips_in_scope": len(scoped) - sum(len(ids) - 1 for ids, _m in groups),
        "sources": {
            "ledger": "paper_closed_trades (readonly)",
            "history_snapshots": str(Path(output_dir) / "history"),
            "log_files_read": log_files,
        },
        "selection": {"trade_id": trade_id, "symbol": symbol, "last": last},
        "trades": selected if detailed else all_built,
        "detailed": detailed,
        "aggregate": aggregate(all_built, groups),
    }


# --------------------------------------------------------------------------
# Text output
# --------------------------------------------------------------------------

def _f(v: Any, spec: str, na: str = "n/a") -> str:
    x = _finite(v)
    return na if x is None else format(x, spec)


def _usd(v: Any) -> str:
    x = _finite(v)
    return "n/a" if x is None else f"${x:,.2f}"


def _status_or(d: Dict[str, Any]) -> Optional[str]:
    return None if d.get("status") == "ok" else f"unavailable ({d.get('reason')})"


def _basis_label(basis: Any) -> str:
    return {COST_BASIS_NEW: "net of entry+exit costs",
            COST_BASIS_OLD: "OLD basis (exit before 2026-11-18): exit cost only"}.get(
                basis, "cost basis unavailable")


def format_trade_line(t: Dict[str, Any]) -> str:
    ex = " EXCLUDED" if t["excluded"] else ""
    return (f"#{t['trade_id']:<4} {t['symbol']:<6} {(t['entry_ts'] or 'n/a')[:10]} -> "
            f"{(t['exit_ts'] or 'n/a')[:10]}  P&L {_usd(t['realized_pnl'])} "
            f"({_f(t['pnl_pct_on_entry_notional'], '+.2%')} of entry notional; stored pct "
            f"{_f(t['stored_realized_pnl_pct'], '+.2%')}; {_basis_label(t.get('cost_basis'))})  hold {_f(t['hold_days'], '.1f')}d  "
            f"{t['close_reason']}  clump {t['entries_same_day'] or 'n/a'}{ex}")


def format_trade(t: Dict[str, Any]) -> List[str]:
    lines = ["", format_trade_line(t)]
    if t["excluded"]:
        lines.append(f"  Excluded from the freeze count: {t['exclusion_reason']}")
    lines.append(f"  Entry {t['entry_ts']} @ {_f(t['entry_price'], '.4f')}; exit {t['exit_ts']} @ "
                 f"{_f(t['exit_price'], '.4f')}; qty {_f(t['qty'], '.4f')}; commission "
                 f"{_usd(t['commission'])}")
    ent, ext = t["entry_decision"], t["exit_decision"]
    msg = _status_or(ent)
    if msg:
        lines.append(f"  Entry decision: {msg}")
    else:
        lines.append(f"  Entry decision: {ent.get('action_signal')} score {_f(ent.get('score'), '.0f')}, "
                     f"Kelly pre/post regime {_f(ent.get('kelly_target_pre_regime'), '.4f')}/"
                     f"{_f(ent.get('kelly_target_post_regime'), '.4f')}, macro {ent.get('macro_status')}, "
                     f"HMM risk-on {_f(ent.get('hmm_risk_on_probability'), '.3f')}, decision price "
                     f"{_f(ent.get('price_at_decision'), '.4f')}")
        comps = ent.get("score_components")
        if isinstance(comps, dict) and comps:
            nz = {k: v for k, v in comps.items() if _finite(v) not in (None, 0.0)}
            lines.append("    score components (non-zero): "
                         + (", ".join(f"{k} {_f(v, '+.1f')}" for k, v in sorted(nz.items())) or "none"))
    msg = _status_or(ext)
    if msg:
        lines.append(f"  Exit decision: {msg}")
    else:
        lines.append(f"  Exit decision: {ext.get('exit_signal')} score {_f(ext.get('score'), '.0f')}, "
                     f"macro {ext.get('macro_status')}, HMM risk-on "
                     f"{_f(ext.get('hmm_risk_on_probability'), '.3f')}, fill vs decision "
                     f"{_f(ext.get('exit_fill_vs_decision_pct'), '+.2%')}")
    for label, key in (("entry", "at_entry_snapshot"), ("exit", "at_exit_snapshot")):
        r = t["regime"][key]
        msg = _status_or(r)
        lines.append(f"  Regime at {label} (snapshot): " + (msg or (
            f"HMM state {r.get('hmm_regime_state')}, risk-on {_f(r.get('hmm_risk_on_probability'), '.3f')}, "
            f"market {r.get('market_regime')} ({r.get('source')}, "
            f"{_f(r.get('snapshot_age_hours'), '.1f')}h before)")))
    e = t["excursion"]
    msg = _status_or(e)
    lines.append("  MFE/MAE: " + (msg or f"MFE {_f(e.get('mfe_pct'), '+.1%')}, "
                                        f"MAE {_f(e.get('mae_pct'), '.1%')} ({e.get('source')})"))
    return lines


def format_aggregate(a: Dict[str, Any]) -> List[str]:
    def table(title: str, groups: Dict[str, Dict[str, Any]]) -> List[str]:
        out = ["", title]
        for k, g in groups.items():
            out.append(f"  {k:<28} n={g['n']:<3} P&L {_usd(g['total_pnl']):>12}  mean "
                       f"{_usd(g['mean_pnl']):>10}  win {_f(g['win_rate'], '.0%'):>4}  mean % of "
                       f"entry notional {_f(g['mean_pnl_pct_on_entry_notional'], '+.2%')}  stored pct "
                       f"{_f(g['mean_stored_realized_pnl_pct'], '+.2%')}")
        return out
    o = a["overall"]
    lines = ["", (f"Aggregate (excluded trades left out): n={o['n']}, P&L "
                  f"{_usd(o['total_pnl'])}, win rate {_f(o['win_rate'], '.0%')} (same basis; net of "
                  f"entry+exit costs from 2026-11-18, exit cost only before -- see the cost basis table)")]
    lines += table("By cost basis (net_entry_and_exit = exits from 2026-11-18)", a["by_cost_basis"])
    lines += table("By close reason", a["by_close_reason"])
    lines += table("By entry day (ET clump)", a["by_entry_day_et"])
    lines += table("By regime at entry (decision macro_status)",
                   a["by_regime_at_entry_decision_macro_status"])
    lines += table("By regime at entry (decision HMM risk-on)",
                   a["by_regime_at_entry_decision_hmm_risk_on"])
    lines += table("By regime at entry (history snapshot HMM state)",
                   a["by_regime_at_entry_snapshot_hmm_state"])
    for ex in a["excluded_trades"]:
        lines.append(f"Excluded: trade {ex['trade_id']} {ex['symbol']} -- {ex['reason']}")
    return lines


def main(argv: Optional[List[str]] = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only post-mortem of closed paper trades.")
    sel = parser.add_mutually_exclusive_group()
    sel.add_argument("--trade-id", type=int)
    sel.add_argument("--symbol")
    sel.add_argument("--last", type=int)
    parser.add_argument("--aggregate", action="store_true", help="aggregate tables only")
    parser.add_argument("--strategy", default=PIPELINE_STRATEGY_ID,
                        help="strategy_id to report (default main_pipeline; 'all' for every row)")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    try:
        report = collect(strategy=args.strategy, trade_id=args.trade_id, symbol=args.symbol,
                         last=args.last)
    except Exception as exc:  # noqa: BLE001 -- report the failure, never a fabricated report
        err = {"status": _UNAVAILABLE, "reason": f"{type(exc).__name__}: {exc}"}
        print(json.dumps(err, indent=2) if args.json else f"Post-mortem unavailable: {err['reason']}")
        return 1
    if args.aggregate:
        report = {k: v for k, v in report.items() if k != "trades"}
    if args.json:
        print(json.dumps(report, indent=2, default=str))
        return 0
    print(f"Trade post-mortem ({report['strategy']}): {report['n_closed_trades_in_scope']} closed "
          f"trade(s) in scope; logs read: {', '.join(report['sources']['log_files_read']) or 'none'}")
    for key, note in (report.get("notes") or {}).items():
        print(f"Note ({key}): {note}")
    if not args.aggregate:
        if not report["trades"]:
            print("No closed trades match the selection.")
        for t in report["trades"]:
            for line in (format_trade(t) if report["detailed"] else [format_trade_line(t)]):
                print(line)
    for line in format_aggregate(report["aggregate"]):
        print(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
