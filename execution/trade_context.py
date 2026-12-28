"""
Decision context for pipeline paper orders (telemetry only).

``main_orchestrator._execute_broker_orders`` attaches the dict built here to
``OrderIntent.decision_context`` AFTER the order's trading fields are final.
``FMPPaperBroker`` turns it into extra ``PaperAccountStore.apply_fill`` keyword
arguments so that:

* an opening fill writes a ``paper_entry_snapshots`` row (score, regime,
  forecast, sizing inputs, rationale), and
* a closing fill records the real exit trigger as ``close_reason``
  (``signal_risk_reduce`` etc.) plus ``paper_closed_trades.exit_context_json``.

Rules:

* Nothing here influences sizing, the risk gate, the kill switch or
  ``make_client_order_id``. ``OrderManager`` never reads the context.
* CONSTRAINT #4: every value comes from the row the decision used. Missing,
  NaN, inf or placeholder values become ``None``, never ``0.0``.
* This is observability, so it fails open for the order: every public
  function here catches its own errors, and callers wrap them again.
* The snapshot's ``conviction`` column stays ``None`` for pipeline trades:
  the strategy engine has no 0-1 conviction. The advisory engine's
  same-cycle conviction is kept only inside ``key_indicators_json`` under
  ``advisory_conviction_same_cycle`` so the retrospective calibration never
  silently measures a different engine.

Stdlib only (no pandas/settings import) so it stays cheap to import and test.
``row`` is any mapping with ``.get`` (a pandas row works).
"""

from __future__ import annotations

import json
import logging
import math
from typing import Any, Dict, Mapping, Optional

logger = logging.getLogger(__name__)

# 2 (2026-11-21): entry/exit/stop payloads carry "macro_inputs".
CONTEXT_SCHEMA_VERSION = 2

# Must equal main_orchestrator.EXIT_SIGNALS (pinned by a test).
EXIT_SIGNAL_CLOSE_REASONS: Dict[str, str] = {
    "SELL": "signal_sell",
    "TRIM": "signal_trim",
    "RISK REDUCE": "signal_risk_reduce",
    "AVOID": "signal_avoid",
}

_ENTRY_JSON_BUDGET = 8000
_EXIT_JSON_BUDGET = 4000
_MAX_DEPTH = 4


def _get(row: Any, key: str) -> Any:
    if row is None:
        return None
    try:
        return row.get(key)
    except Exception:  # noqa: BLE001 -- exotic row object: treat as missing
        return None


from numeric_utils import finite_or_none as _finite_or_none  # shared finite-number helper (one implementation; 2026-11-19)


def _positive_or_none(value: Any) -> Optional[float]:
    out = _finite_or_none(value)
    return out if out is not None and out > 0 else None


def _str_or_none(value: Any, max_len: int) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        text = str(value).strip()
    except Exception:  # noqa: BLE001
        return None
    if not text or text.lower() in ("nan", "none", "n/a"):
        return None
    return text[:max_len]


def _bool_or_none(value: Any) -> Optional[bool]:
    # Only a real bool says anything (numpy bool included); NaN/absent is unknown.
    if isinstance(value, bool):
        return value
    if type(value).__name__ == "bool_":
        return bool(value)
    return None


def _json_safe(obj: Any, depth: int = 0) -> Any:
    """Convert to JSON-safe python. NaN/inf -> None; unknown objects -> str."""
    if depth > _MAX_DEPTH:
        return None
    if obj is None or isinstance(obj, (str, bool)):
        return obj
    if isinstance(obj, int):
        return obj
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if type(obj).__name__ == "bool_":
        return bool(obj)
    if hasattr(obj, "item") and not isinstance(obj, (dict, list, tuple)):
        try:
            return _json_safe(obj.item(), depth + 1)
        except Exception:  # noqa: BLE001
            pass
    if isinstance(obj, Mapping):
        return {str(k): _json_safe(v, depth + 1) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_json_safe(v, depth + 1) for v in obj]
    try:
        return str(obj)[:500]
    except Exception:  # noqa: BLE001
        return None


_TEXT_TRIM_LENGTHS = (400, 120)


def _dumps_within_budget(payload: Dict[str, Any], budget: int, drop_order: tuple,
                         trim_text_keys: tuple = ()) -> str:
    """Serialise ``payload`` within ``budget`` bytes.

    First shorten the long free-text fields in ``trim_text_keys`` (to 400, then
    120 characters), then drop the keys in ``drop_order`` one at a time.
    """
    data = dict(payload)
    text = json.dumps(data, sort_keys=True, allow_nan=False)
    for limit in _TEXT_TRIM_LENGTHS:
        if len(text) <= budget:
            break
        trimmed = False
        for key in trim_text_keys:
            val = data.get(key)
            if isinstance(val, str) and len(val) > limit:
                data[key] = val[: limit - 1] + "…"
                trimmed = True
        if trimmed:
            data["context_status"] = "truncated"
            text = json.dumps(data, sort_keys=True, allow_nan=False)
    for key in drop_order:
        if len(text) <= budget:
            break
        if key in data and data[key] is not None:
            data[key] = None
            data["context_status"] = "truncated"
            text = json.dumps(data, sort_keys=True, allow_nan=False)
    if len(text) > budget:
        # Last resort: keep only the scalar header so the JSON stays valid.
        minimal = {
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "context_status": "truncated",
        }
        text = json.dumps(minimal, sort_keys=True, allow_nan=False)
    return text


def exit_close_reason(signal: Any) -> Optional[str]:
    """``signal_<name>`` for an EXIT_SIGNALS member, else None (store keeps 'flatten')."""
    if signal is None:
        return None
    try:
        key = str(signal).strip().upper()
    except Exception:  # noqa: BLE001
        return None
    return EXIT_SIGNAL_CLOSE_REASONS.get(key)


def _advisory_conviction(row: Any) -> Optional[float]:
    # AdvisoryOverlayStep blank-fills Advisory_Conviction with 0.0 for symbols
    # it never evaluated (Advisory_Action == ""). That 0.0 is a placeholder,
    # not a measurement, so only trust the value when the action is real.
    action = _str_or_none(_get(row, "Advisory_Action"), 50)
    if action is None:
        return None
    value = _finite_or_none(_get(row, "Advisory_Conviction"))
    if value is None or value < 0.0 or value > 1.0:
        return None
    return value


def _status(values: Dict[str, Any]) -> str:
    return "ok" if all(v is not None for v in values.values()) else "partial"


# MacroEconomicDTO attribute -> recorded key. Numeric readings only.
_MACRO_VALUE_FIELDS = (
    ("yield_curve", "yield_curve_10y2y"),
    ("credit_spread", "high_yield_oas"),
    ("vix", "vix"),
    ("sahm_rule_indicator", "sahm_rule_indicator"),
    ("inflation", "inflation"),
    ("nominal_10y", "nominal_10y"),
    ("hmm_risk_on_probability", "hmm_risk_on_probability"),
    ("hmm_raw_risk_on_probability", "hmm_raw_risk_on_probability"),
)
# The readings the macro kill switch and rules-based regime are computed from;
# macro_inputs_status is "partial" when any is unmeasured.
_MACRO_CORE_KEYS = ("yield_curve_10y2y", "high_yield_oas", "vix", "sahm_rule_indicator")


def _safe_attr(obj: Any, name: str) -> Any:
    try:
        return getattr(obj, name, None)
    except Exception:  # noqa: BLE001 -- a raising property reads as unknown
        return None


def macro_inputs_snapshot(macro_dto: Any) -> Optional[Dict[str, Any]]:
    """The macro inputs a paper decision used, for replaying it later.

    ``macro_dto`` is the ``MacroEconomicDTO`` that ``_execute_broker_orders``
    hands to ``PreTradeRiskGate`` (its macro kill-switch check) and to these
    builders, so this records the same object the gate saw. ``None`` when no
    DTO was given (never a reconstructed one). Non-finite readings become
    ``None``, never ``0.0``; ``macro_data_as_of`` keeps ``None`` dates for
    placeholder values; ``kill_switch``/``market_regime`` are the DTO's own
    verdicts, each ``None`` if computing it raised. Never raises.
    """
    if macro_dto is None:
        return None
    try:
        out: Dict[str, Any] = {
            key: _finite_or_none(_safe_attr(macro_dto, attr)) for attr, key in _MACRO_VALUE_FIELDS
        }
        out["data_unavailable"] = _bool_or_none(_safe_attr(macro_dto, "data_unavailable"))
        out["sahm_used_fallback"] = _bool_or_none(_safe_attr(macro_dto, "sahm_used_fallback"))
        as_of = _safe_attr(macro_dto, "macro_data_as_of")
        out["macro_data_as_of"] = _json_safe(as_of) if isinstance(as_of, Mapping) else None
        out["hmm_regime_state"] = _str_or_none(_safe_attr(macro_dto, "hmm_regime_state"), 50)
        out["hmm_data_as_of"] = _str_or_none(_safe_attr(macro_dto, "hmm_data_as_of"), 30)
        out["hmm_calibration_enabled"] = _bool_or_none(_safe_attr(macro_dto, "hmm_calibration_enabled"))
        built = _safe_attr(macro_dto, "date")
        try:
            out["dto_built_at"] = built.isoformat() if built is not None else None
            # MacroEconomicDTO.date defaults to a naive datetime.now() (machine
            # local time); say so rather than guess a zone.
            out["dto_built_at_is_naive"] = (built.tzinfo is None) if built is not None else None
        except Exception:  # noqa: BLE001
            out["dto_built_at"] = None
            out["dto_built_at_is_naive"] = None
        out["kill_switch"] = _bool_or_none(_safe_attr(macro_dto, "killSwitch"))
        out["market_regime"] = _str_or_none(_safe_attr(macro_dto, "market_regime"), 50)
        # "ok" only when the core readings are measured: finite AND the DTO
        # says no placeholder was substituted (a FRED-outage fallback is
        # finite but fabricated; unknown provenance is not "ok" either).
        complete = (
            all(out[k] is not None for k in _MACRO_CORE_KEYS)
            and out["kill_switch"] is not None
            and out["data_unavailable"] is False
        )
        out["macro_inputs_status"] = "ok" if complete else "partial"
        return out
    except Exception as exc:  # noqa: BLE001 -- telemetry never blocks an order
        logger.warning("macro_inputs_snapshot failed: %s", exc)
        return {"macro_inputs_status": "unavailable", "error": str(exc)[:200]}


def _signal_weight_fields(macro_regime: Any) -> Dict[str, Any]:
    """``signal_weights_mode`` + applied multiplier map. Never raises."""
    try:
        from signals.dynamic_weights import entry_context_fields  # noqa: PLC0415

        return entry_context_fields(macro_regime or "")
    except Exception as exc:  # noqa: BLE001 -- telemetry never blocks an order
        logger.debug("signal weight entry fields unavailable: %s", exc)
        return {"signal_weights_mode": None, "signal_weight_multipliers_applied": None}


def build_entry_context(
    row: Any,
    *,
    sizing_source: str,
    effective_weight: Any,
    equity: Any,
    price: Any,
    macro_dto: Any = None,
) -> Dict[str, Any]:
    """Entry context for a pipeline BUY. Never raises."""
    try:
        score = _finite_or_none(_get(row, "Score"))
        macro_regime = _str_or_none(_get(row, "Macro Status"), 50)
        if macro_regime is None and macro_dto is not None:
            macro_regime = _str_or_none(getattr(macro_dto, "market_regime", None), 50)
        raw_forecast = _positive_or_none(_get(row, "Forecast_30"))
        rationale = _str_or_none(_get(row, "Actionable Advice Signal"), 2000)
        source = _str_or_none(sizing_source, 20) or "unknown"

        core = {
            "action_signal": _str_or_none(_get(row, "Action Signal"), 30),
            "score": score,
            "kelly_target_row": _finite_or_none(_get(row, "Kelly Target")),
            "effective_weight": _finite_or_none(effective_weight),
            "price_at_decision": _positive_or_none(price),
            "equity_at_decision": _positive_or_none(equity),
            "macro_status": macro_regime,
            "forecast_30": raw_forecast,
        }
        indicators: Dict[str, Any] = dict(core)
        indicators.update({
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "context_status": _status(core),
            "sizing_source": source,
            "kelly_target_pre_regime": _finite_or_none(_get(row, "Kelly_Target_Pre_Regime")),
            "kelly_target_post_regime": _finite_or_none(_get(row, "Kelly_Target_Post_Regime")),
            "regime_multiplier": _finite_or_none(_get(row, "Regime_Multiplier")),
            "meta_label_composite": _finite_or_none(_get(row, "Meta_Label_Composite")),
            "sizing_binding_constraint": _str_or_none(_get(row, "Sizing_Binding_Constraint"), 50),
            "hmm_regime_state": _json_safe(_get(row, "HMM_Regime_State")),
            "hmm_risk_on_probability": _finite_or_none(_get(row, "HMM_Risk_On_Probability")),
            "dual_momentum_signal": _str_or_none(_get(row, "DualMomentum_Signal"), 30),
            "garch_vol": _finite_or_none(_get(row, "GARCH_Vol")),
            # Entry-time ATR(14): the protective ATR stop
            # (execution/paper_entry_rules.py, PAPER_PIPELINE_ATR_STOP_MULTIPLE)
            # measures from this, not from a later ATR. Non-positive -> None
            # (processing_engine fills a missing ATR with 0).
            "atr_at_entry": _positive_or_none(_get(row, "ATR")),
            "forecast_30_pct": _finite_or_none(_get(row, "Forecast_30_Pct")),
            "forecast_30_is_fallback": _bool_or_none(_get(row, "Forecast_30_Is_Fallback")),
            "advisory_action": _str_or_none(_get(row, "Advisory_Action"), 50),
            "advisory_conviction_same_cycle": _advisory_conviction(row),
            "advisory_rationale": _str_or_none(_get(row, "Advisory_Rationale"), 500),
            "score_components": _json_safe(_get(row, "Score_Components")),
            # Pre-clamp score (Score is capped at 100); None when unmeasurable.
            "score_uncapped": _finite_or_none(_get(row, "Score_Uncapped")),
            "macro_inputs": macro_inputs_snapshot(macro_dto),
        })
        # Dynamic signal weights (signals/dynamic_weights.py): the mode and,
        # in mode "on", the multipliers applied to this entry's score. None
        # map in off/shadow (every applied multiplier is 1.0 there).
        indicators.update(_signal_weight_fields(macro_regime))
        # score_components is the paper -> model feedback loop's key input
        # (pilots/paper_outcomes.py attributes realized pnl to it), so it is
        # the LAST thing to go: long free-text fields are trimmed first, then
        # the bulky optional blocks are dropped.
        key_indicators_json = _dumps_within_budget(
            indicators, _ENTRY_JSON_BUDGET,
            drop_order=("signal_weight_multipliers_applied", "advisory_rationale",
                        "hmm_regime_state", "macro_inputs", "score_components"),
            trim_text_keys=("advisory_rationale",),
        )
        return {
            "kind": "entry",
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "provenance": "signal_driven",
            "provenance_tag": f"main_pipeline:{source}"[:100],
            # Deliberately None: the strategy engine has no 0-1 conviction.
            "conviction": None,
            "macro_regime": macro_regime,
            "signal_score": score,
            "raw_forecast": raw_forecast,
            # No column records which forecast model won; never invent one.
            "forecast_model": None,
            "key_indicators_json": key_indicators_json,
            "decision_rationale": rationale,
        }
    except Exception as exc:  # noqa: BLE001 -- telemetry never blocks an order
        logger.warning("build_entry_context failed: %s", exc)
        return {
            "kind": "entry",
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "provenance": "signal_driven",
            "provenance_tag": "main_pipeline:context_unavailable",
            "key_indicators_json": json.dumps({
                "context_schema_version": CONTEXT_SCHEMA_VERSION,
                "context_status": "unavailable",
                "error": str(exc)[:200],
            }, sort_keys=True),
        }


def entry_slippage(fill_price: Any, side: Any, key_indicators_json: Any) -> Optional[float]:
    """Opening fill against the price the decision used, as a fraction; positive
    is a worse fill. None when either price or the side was not recorded.

    A split while the position is held rebases the snapshot's ``entry_price``
    but not its decision record, so the decision price is rebased here.
    """
    fill = _positive_or_none(fill_price)
    try:
        context = json.loads(key_indicators_json) if key_indicators_json else None
    except (TypeError, ValueError):
        return None
    decision = _positive_or_none(context.get("price_at_decision")) if isinstance(context, dict) else None
    sign = {"buy": 1.0, "long": 1.0, "sell": -1.0, "short": -1.0}.get(str(side or "").strip().lower())
    if fill is None or decision is None or sign is None:
        return None
    for action in context.get("corporate_actions") or []:
        if isinstance(action, dict) and action.get("action") == "split":
            ratio = _positive_or_none(action.get("ratio"))
            if ratio is None:
                return None
            decision /= ratio
    return sign * (fill - decision) / decision


def entry_slippage_by_trade(engine: Any, trade_ids: Any) -> Dict[int, float]:
    """``{trades.trade_id: entry_slippage}`` for bridged paper closes, one query.

    Both prices come from the entry snapshot: shares added later do not change
    them, and :func:`entry_slippage` handles a split. A trade with no snapshot is absent.
    Never raises: display only.
    """
    try:
        ids = sorted({int(t) for t in trade_ids})
        if not ids or engine is None:
            return {}
        from sqlalchemy import bindparam, inspect, text

        insp = inspect(engine)
        if not (insp.has_table("paper_closed_trades") and insp.has_table("paper_entry_snapshots")):
            return {}
        query = text(
            "SELECT c.bridged_trade_id, s.entry_price, s.side, s.key_indicators_json "
            "FROM paper_closed_trades c JOIN paper_entry_snapshots s ON s.snapshot_id = c.entry_snapshot_id "
            "WHERE c.bridged_trade_id IN :ids"
        ).bindparams(bindparam("ids", expanding=True))
        out: Dict[int, float] = {}
        with engine.connect() as conn:
            for start in range(0, len(ids), 500):  # SQLite caps bound parameters
                for tid, fill, side, context in conn.execute(query, {"ids": ids[start:start + 500]}):
                    value = entry_slippage(fill, side, context)
                    if value is not None:
                        out[int(tid)] = value
        return out
    except Exception as exc:  # noqa: BLE001 -- telemetry never blocks a cycle
        logger.warning("entry_slippage_by_trade failed: %s", exc)
        return {}


def build_exit_context(row: Any, *, signal: Any, held_qty: Any, macro_dto: Any = None) -> Dict[str, Any]:
    """Exit context for a pipeline SELL on an EXIT_SIGNALS row. Never raises."""
    try:
        exit_signal = _str_or_none(signal, 30)
        core = {
            "exit_signal": exit_signal,
            "score": _finite_or_none(_get(row, "Score")),
            "price_at_decision": _positive_or_none(_get(row, "Price")),
            "macro_status": _str_or_none(_get(row, "Macro Status"), 50),
        }
        payload: Dict[str, Any] = dict(core)
        payload.update({
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "context_status": _status(core),
            "held_qty": _finite_or_none(held_qty),
            "kelly_target_row": _finite_or_none(_get(row, "Kelly Target")),
            "dual_momentum_signal": _str_or_none(_get(row, "DualMomentum_Signal"), 30),
            "hmm_regime_state": _json_safe(_get(row, "HMM_Regime_State")),
            "hmm_risk_on_probability": _finite_or_none(_get(row, "HMM_Risk_On_Probability")),
            "regime_multiplier": _finite_or_none(_get(row, "Regime_Multiplier")),
            "meta_label_composite": _finite_or_none(_get(row, "Meta_Label_Composite")),
            "actionable_advice": _str_or_none(_get(row, "Actionable Advice Signal"), 1000),
            "advisory_action": _str_or_none(_get(row, "Advisory_Action"), 50),
            "advisory_rationale": _str_or_none(_get(row, "Advisory_Rationale"), 500),
            "macro_inputs": macro_inputs_snapshot(macro_dto),
        })
        return {
            "kind": "exit",
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "close_reason": exit_close_reason(signal),
            "exit_context_json": _dumps_within_budget(
                payload, _EXIT_JSON_BUDGET,
                drop_order=("advisory_rationale", "actionable_advice", "hmm_regime_state", "macro_inputs"),
            ),
        }
    except Exception as exc:  # noqa: BLE001 -- telemetry never blocks an order
        logger.warning("build_exit_context failed: %s", exc)
        return {
            "kind": "exit",
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "close_reason": exit_close_reason(signal),
            "exit_context_json": None,
        }


# close_reason for a protective ATR stop (execution/paper_entry_rules.py).
# Not an EXIT_SIGNALS member: it closes on price, not on an Action Signal.
STOP_ATR_CLOSE_REASON = "stop_atr"


def build_stop_exit_context(
    row: Any,
    *,
    held_qty: Any,
    entry_price: Any,
    atr: Any,
    atr_source: Any,
    multiple: Any,
    stop_level: Any,
    price_at_decision: Any,
    macro_dto: Any = None,
    stop_check_quote: Any = None,
) -> Dict[str, Any]:
    """Exit context for a pipeline SELL triggered by the ATR stop. Never raises.

    ``close_reason`` is always ``stop_atr`` (fits String(20)); the payload
    records the stop arithmetic so the close can be audited later.
    ``stop_check_quote`` (an extended-hours stop judged on a detection-only
    stop-check bid, ``extended_quotes.quote_summary``) is recorded with
    ``price_source`` ``ext_stop_check_bid``, so an audit can tell an older or
    wider trigger quote from a fill-usable one.
    """
    try:
        core = {
            "exit_trigger": "atr_stop",
            "price_at_decision": _positive_or_none(price_at_decision),
            "stop_level": _finite_or_none(stop_level),
            "atr": _positive_or_none(atr),
            "atr_multiple": _positive_or_none(multiple),
            "entry_price": _positive_or_none(entry_price),
        }
        payload: Dict[str, Any] = dict(core)
        payload.update({
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "context_status": _status(core),
            "atr_source": _str_or_none(atr_source, 30),
            "exit_signal": _str_or_none(_get(row, "Action Signal"), 30),
            "held_qty": _finite_or_none(held_qty),
            "score": _finite_or_none(_get(row, "Score")),
            "macro_status": _str_or_none(_get(row, "Macro Status"), 50),
            "kelly_target_row": _finite_or_none(_get(row, "Kelly Target")),
            "hmm_risk_on_probability": _finite_or_none(_get(row, "HMM_Risk_On_Probability")),
            "regime_multiplier": _finite_or_none(_get(row, "Regime_Multiplier")),
            "advisory_action": _str_or_none(_get(row, "Advisory_Action"), 50),
            "macro_inputs": macro_inputs_snapshot(macro_dto),
        })
        if isinstance(stop_check_quote, dict):
            payload["price_source"] = "ext_stop_check_bid"
            payload["stop_check_quote"] = {
                k: stop_check_quote.get(k) for k in ("bid", "ask", "quote_ts", "spread_bps")
            }
        return {
            "kind": "exit",
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "close_reason": STOP_ATR_CLOSE_REASON,
            "exit_context_json": _dumps_within_budget(
                payload, _EXIT_JSON_BUDGET, drop_order=("advisory_action", "macro_inputs"),
            ),
        }
    except Exception as exc:  # noqa: BLE001 -- telemetry never blocks an order
        logger.warning("build_stop_exit_context failed: %s", exc)
        return {
            "kind": "exit",
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "close_reason": STOP_ATR_CLOSE_REASON,
            "exit_context_json": None,
        }


# close_reasons of rule study S5's two adoption keys on main_pipeline's paper
# exits (PAPER_PIPELINE_TRAILING_STOP_ENABLED / PAPER_PIPELINE_TIME_STOP_SESSIONS;
# D2 S5 PR 3). Equal to execution.rule_shadow's (pinned by a test); both fit
# paper_closed_trades.close_reason (String(20)).
STOP_TRAILING_CLOSE_REASON = "stop_trailing"
TIME_STOP_CLOSE_REASON = "time_stop"


def _exit_rule_payload(row: Any, core: Dict[str, Any], *, held_qty: Any, macro_dto: Any) -> Dict[str, Any]:
    payload: Dict[str, Any] = dict(core)
    payload.update({
        "context_schema_version": CONTEXT_SCHEMA_VERSION,
        "context_status": _status(core),
        "exit_signal": _str_or_none(_get(row, "Action Signal"), 30),
        "held_qty": _finite_or_none(held_qty),
        "score": _finite_or_none(_get(row, "Score")),
        "macro_status": _str_or_none(_get(row, "Macro Status"), 50),
        "kelly_target_row": _finite_or_none(_get(row, "Kelly Target")),
        "hmm_risk_on_probability": _finite_or_none(_get(row, "HMM_Risk_On_Probability")),
        "regime_multiplier": _finite_or_none(_get(row, "Regime_Multiplier")),
        "advisory_action": _str_or_none(_get(row, "Advisory_Action"), 50),
        "macro_inputs": macro_inputs_snapshot(macro_dto),
    })
    return payload


def build_trailing_stop_exit_context(
    row: Any,
    *,
    held_qty: Any,
    entry_price: Any,
    high_water: Any,
    atr: Any,
    atr_source: Any,
    multiple: Any,
    stop_level: Any,
    price_at_decision: Any,
    macro_dto: Any = None,
    stop_check_quote: Any = None,
) -> Dict[str, Any]:
    """Exit context for a pipeline SELL triggered by the trailing stop
    (``PAPER_PIPELINE_TRAILING_STOP_ENABLED``). Never raises.
    ``close_reason`` is always ``stop_trailing``; the payload records the
    stop arithmetic (the mark, the level) and, for an extended-hours stop
    judged on a stop-check bid, that quote (as :func:`build_stop_exit_context`)."""
    try:
        core = {
            "exit_trigger": "trailing_stop",
            "price_at_decision": _positive_or_none(price_at_decision),
            "stop_level": _finite_or_none(stop_level),
            "high_water": _positive_or_none(high_water),
            "atr": _positive_or_none(atr),
            "atr_multiple": _positive_or_none(multiple),
            "entry_price": _positive_or_none(entry_price),
        }
        payload = _exit_rule_payload(row, core, held_qty=held_qty, macro_dto=macro_dto)
        payload["atr_source"] = _str_or_none(atr_source, 30)
        if isinstance(stop_check_quote, dict):
            payload["price_source"] = "ext_stop_check_bid"
            payload["stop_check_quote"] = {
                k: stop_check_quote.get(k) for k in ("bid", "ask", "quote_ts", "spread_bps")
            }
        return {
            "kind": "exit",
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "close_reason": STOP_TRAILING_CLOSE_REASON,
            "exit_context_json": _dumps_within_budget(
                payload, _EXIT_JSON_BUDGET, drop_order=("advisory_action", "macro_inputs"),
            ),
        }
    except Exception as exc:  # noqa: BLE001 -- telemetry never blocks an order
        logger.warning("build_trailing_stop_exit_context failed: %s", exc)
        return {
            "kind": "exit",
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "close_reason": STOP_TRAILING_CLOSE_REASON,
            "exit_context_json": None,
        }


def build_time_stop_exit_context(
    row: Any,
    *,
    held_qty: Any,
    entry_price: Any,
    entry_ts: Any,
    sessions: Any,
    due_date: Any,
    price_at_decision: Any,
    wait_cycles: Any = None,
    macro_dto: Any = None,
) -> Dict[str, Any]:
    """Exit context for a pipeline SELL triggered by the time stop
    (``PAPER_PIPELINE_TIME_STOP_SESSIONS``). Never raises. ``close_reason``
    is always ``time_stop``; the payload records the session count, the due
    ET date, the entry time and the cycles it waited for a usable price."""
    try:
        core = {
            "exit_trigger": "time_stop",
            "price_at_decision": _positive_or_none(price_at_decision),
            "time_stop_sessions": (int(sessions) if isinstance(sessions, int) and not isinstance(sessions, bool)
                                   else None),
            "time_stop_due_date": _str_or_none(due_date, 10),
            "entry_price": _positive_or_none(entry_price),
        }
        payload = _exit_rule_payload(row, core, held_qty=held_qty, macro_dto=macro_dto)
        payload["entry_ts"] = _str_or_none(entry_ts.isoformat() if hasattr(entry_ts, "isoformat") else entry_ts,
                                           40)
        payload["time_stop_wait_cycles"] = (int(wait_cycles) if isinstance(wait_cycles, int)
                                            and not isinstance(wait_cycles, bool) else None)
        return {
            "kind": "exit",
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "close_reason": TIME_STOP_CLOSE_REASON,
            "exit_context_json": _dumps_within_budget(
                payload, _EXIT_JSON_BUDGET, drop_order=("advisory_action", "macro_inputs"),
            ),
        }
    except Exception as exc:  # noqa: BLE001 -- telemetry never blocks an order
        logger.warning("build_time_stop_exit_context failed: %s", exc)
        return {
            "kind": "exit",
            "context_schema_version": CONTEXT_SCHEMA_VERSION,
            "close_reason": TIME_STOP_CLOSE_REASON,
            "exit_context_json": None,
        }


_ENTRY_KWARGS = (
    "provenance", "provenance_tag", "conviction", "macro_regime", "signal_score",
    "raw_forecast", "forecast_model", "key_indicators_json", "decision_rationale",
)


def apply_fill_kwargs(ctx: Any) -> Dict[str, Any]:
    """Map a decision context to extra ``PaperAccountStore.apply_fill`` kwargs.

    ``None``/non-dict/unknown kind -> ``{}`` (today's exact call). Never raises.
    """
    try:
        if not isinstance(ctx, dict):
            return {}
        kind = ctx.get("kind")
        if kind == "entry":
            return {k: ctx.get(k) for k in _ENTRY_KWARGS if k in ctx}
        if kind == "exit":
            out: Dict[str, Any] = {}
            if ctx.get("close_reason") is not None:
                out["close_reason"] = ctx.get("close_reason")
            if ctx.get("exit_context_json") is not None:
                out["exit_context_json"] = ctx.get("exit_context_json")
            return out
        return {}
    except Exception as exc:  # noqa: BLE001
        logger.warning("apply_fill_kwargs failed: %s", exc)
        return {}
