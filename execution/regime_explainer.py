"""Regime explainer: one read-only report of the live HMM regime, the risk gate's HMM block, the sizing regime multiplier, the macro kill switch and, for a symbol, how its queued intent was scaled or blocked. ``python -m execution.regime_explainer [--symbol X] [--json]``."""

# =============================================================================
# MODULE: REGIME EXPLAINER  (observability, read-only)
# File: execution/regime_explainer.py
#
# Plan: .claude/agent_tools_regime_explainer_and_preflight_check_implementation_plan.md
#
# Where each number comes from (no new regime math lives here):
#   * The live reading is ``pipeline.advisory_inputs.build_macro_dto(persist=False)``
#     — the FRED read, Sahm reading, ``data_unavailable`` flag and
#     ``MacroEngine.compute_hmm_risk_on_probability`` the pipeline uses, read-only:
#     a read-only bars store (a stale SPY cache is live-fetched, never upserted),
#     no ``macro_history`` upsert, and the HMM fitted on a copy of the
#     process-wide detector. A fresh process fits the HMM fresh; the daemon's
#     warm detector refits at most every ``HMM_RETRAIN_FREQ_DAYS``, so the two
#     numbers can differ.
#   * Two times are reported: ``computed_at`` (wall clock, when the read ran)
#     and ``data_as_of`` (the trading date of the last SPY bar the HMM was
#     fitted on). A stale bars cache makes them differ; the text says so, and
#     the preflight vetoes BUYs on it (``regime_data_stale``).
#   * Gate verdicts come from the real ``PreTradeRiskGate`` checks
#     (``hmm_regime_check`` / ``macro_kill_switch_check``, side_effects=False).
#   * The regime multiplier comes from ``signals/regime_multiplier.py``.
#   * The preflight's regime veto comes from ``execution/agentic_preflight.py``.
#
# CONSTRAINT #4: every unavailable value is None / "unavailable", never 0.
# When the macro DTO says ``data_unavailable``, its VIX/Sahm/curve/OAS are
# substituted defaults, so all four are reported unavailable.
# CONSTRAINT #6: nothing here raises out of ``explain()``; a failed read is
# reported, and the preflight treats it as a veto.
#
# This file defines no function or class named like an order-submission call.
# =============================================================================

from __future__ import annotations

import argparse
import json
import logging
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable, Dict, List, Mapping, Optional, Sequence, Tuple

logger = logging.getLogger(__name__)

LIVE_SOURCE = "pipeline.advisory_inputs.build_macro_dto"
UNAVAILABLE = "unavailable"

WORDING_NOTE = (
    "In advisory rationales, 'p=' after 'HMM' is the HMM's probability of the risk-ON state. "
    "Older text read 'HMM signals elevated risk-off pressure (p=0.00)': that p=0.00 meant "
    "risk-on 0.00, i.e. risk-off 1.00. The text now says 'risk-on p=0.00'. The risk gate and "
    "this report state both numbers: risk-off = 1 - risk-on."
)


# ---------------------------------------------------------------------------
# Small helpers (never raise, never fabricate)
# ---------------------------------------------------------------------------

from numeric_utils import finite_or_none as _finite  # shared finite-number helper (one implementation; 2026-11-19)


def _prob(x: Any) -> Optional[float]:
    v = _finite(x)
    return v if v is not None and 0.0 <= v <= 1.0 else None


def _settings() -> Any:
    from settings import settings
    return settings


def _setting(name: str) -> Any:
    try:
        return getattr(_settings(), name)
    except Exception as exc:  # noqa: BLE001
        logger.warning("regime_explainer: settings.%s unavailable (%s)", name, exc)
        return None


def _output_dir(output_dir: Optional[Any]) -> Optional[Path]:
    if output_dir is not None:
        return Path(output_dir)
    out = _setting("OUTPUT_DIR")
    return Path(out) if out is not None else None


def _read_json(path: Optional[Path]) -> Tuple[Optional[Any], str]:
    """``(data, status)``. Status: ``"ok"``, ``"missing"`` (no file, or no
    OUTPUT_DIR), or ``"unreadable: <error>"`` — a file that exists but can't be
    read or parsed is reported as corrupt, never folded into "missing"."""
    if path is None:
        return None, "missing (OUTPUT_DIR unavailable)"
    try:
        return json.loads(path.read_text(encoding="utf-8")), "ok"
    except FileNotFoundError:
        return None, "missing"
    except Exception as exc:  # noqa: BLE001 -- reported, never raised
        return None, f"unreadable: {type(exc).__name__}: {exc}"


def _fmt(x: Optional[float], digits: int = 3) -> str:
    return UNAVAILABLE if x is None else f"{x:.{digits}f}"


# ---------------------------------------------------------------------------
# The live read
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class LiveRegime:
    """One live macro/HMM read: the DTO, when it was computed, or why it failed."""
    computed_at: str
    dto: Any
    error: Optional[str] = None
    source: str = LIVE_SOURCE

    @property
    def data_as_of(self) -> Optional[str]:
        """Trading date of the last SPY bar behind the HMM reading (the DTO's
        ``hmm_data_as_of``); None when unknown. ``computed_at`` is only when
        the read ran."""
        v = getattr(self.dto, "hmm_data_as_of", None) if self.dto is not None else None
        return str(v) if isinstance(v, str) and v else None


def read_live_regime() -> LiveRegime:
    """Build the live ``MacroEconomicDTO`` via ``build_macro_dto(persist=False)``:
    read-only, so this report (and the preflight's live regime read) never writes
    ``price_bars``/``macro_history`` or refits the process-wide HMM. Never raises."""
    try:
        from pipeline.advisory_inputs import build_macro_dto
        dto = build_macro_dto(persist=False)
    except Exception as exc:  # noqa: BLE001 -- reported, never raised
        logger.warning("regime_explainer: live macro read failed (%s)", exc)
        return LiveRegime(datetime.now(timezone.utc).isoformat(), None, f"{type(exc).__name__}: {exc}")
    return LiveRegime(datetime.now(timezone.utc).isoformat(), dto, None)


def regime_fields(dto: Any) -> Dict[str, Any]:
    """The DTO's regime values, honest about gaps.

    ``data_unavailable`` DTOs carry substituted macro defaults and a fail-closed
    "RECESSION" label, so their inputs and labels are reported as None; the
    kill switch verdict (True on such a DTO) is the real gate output and kept.
    """
    out: Dict[str, Any] = {
        "hmm_risk_on_probability": None, "hmm_regime_state": None,
        "market_regime": None, "rules_based_regime": None,
        "macro_data_unavailable": None, "macro_kill_switch": None,
        "vix": None, "sahm_rule": None, "yield_curve_10y_2y": None, "high_yield_oas": None,
    }
    if dto is None:
        return out
    try:
        out["hmm_risk_on_probability"] = _prob(getattr(dto, "hmm_risk_on_probability", None))
        state = getattr(dto, "hmm_regime_state", None)
        out["hmm_regime_state"] = str(state) if state else None
        unavailable = bool(getattr(dto, "data_unavailable", False))
        out["macro_data_unavailable"] = unavailable
        out["macro_kill_switch"] = bool(dto.killSwitch)
        if not unavailable:
            out["market_regime"] = str(dto.market_regime)
            out["rules_based_regime"] = str(dto._rules_based_regime)
            out["vix"] = _finite(getattr(dto, "vix", None))
            out["sahm_rule"] = _finite(getattr(dto, "sahm_rule_indicator", None))
            out["yield_curve_10y_2y"] = _finite(getattr(dto, "yield_curve", None))
            out["high_yield_oas"] = _finite(getattr(dto, "credit_spread", None))
    except Exception as exc:  # noqa: BLE001
        logger.warning("regime_explainer: DTO fields unreadable (%s)", exc)
    return out


def live_regime_now(live: Optional[LiveRegime] = None):
    """The live reading as the preflight's ``RegimeNow`` (both values None on failure)."""
    from execution.agentic_preflight import RegimeNow
    live = live if live is not None else read_live_regime()
    f = regime_fields(live.dto)
    return RegimeNow(f["hmm_risk_on_probability"], f["market_regime"],
                     as_of=live.computed_at, source=live.source, error=live.error,
                     data_as_of=live.data_as_of)


def data_freshness(live: LiveRegime, now: Optional[datetime] = None) -> Dict[str, Any]:
    """How old the data behind the HMM reading is, by the preflight's own rule
    (``agentic_preflight.regime_data_age_days`` / ``REGIME_DATA_MAX_AGE_DAYS``).

    ``stale`` is True when the last SPY bar is older than the limit, None when
    its date is unknown (the preflight vetoes both)."""
    from execution import agentic_preflight as ap
    age = ap.regime_data_age_days(live.data_as_of, now)
    limit = ap.REGIME_DATA_MAX_AGE_DAYS
    stale: Optional[bool] = None if age is None else age > limit
    if live.dto is None:
        note = "no reading"
    elif age is None:
        note = ("data as-of UNKNOWN: the last SPY bar behind the HMM reading is not known, so "
                "the reading may be old; the preflight regime check vetoes BUYs on it "
                "(regime_data_age_unknown)")
    elif stale:
        note = (f"STALE: the HMM was fitted on SPY bars ending {live.data_as_of}, {age} days "
                f"before today (limit {limit}); the reading describes that date, not "
                f"{live.computed_at}. The preflight regime check vetoes BUYs on it "
                "(regime_data_stale)")
    else:
        note = f"last SPY bar {live.data_as_of} ({age} days old, limit {limit})"
    return {"data_as_of": live.data_as_of, "data_age_days": age, "max_data_age_days": limit,
            "data_stale": stale, "freshness_note": note}


# ---------------------------------------------------------------------------
# Report sections
# ---------------------------------------------------------------------------

def _probe_buy(symbol: str) -> Any:
    from execution.broker_base import OrderIntent, OrderSide
    return OrderIntent(strategy_id="regime_explainer_probe", symbol=symbol, side=OrderSide.BUY, qty=1.0)


def _gate_verdict(check_name: str, dto: Any, symbol: str) -> Optional[Dict[str, Any]]:
    """Run one real ``PreTradeRiskGate`` check on a probe BUY; None when it can't run."""
    if dto is None:
        return None
    try:
        from execution.risk_gate import PreTradeRiskGate, RiskContext
        gate = PreTradeRiskGate(side_effects=False)
        r = getattr(gate, check_name)(_probe_buy(symbol), RiskContext(macro=dto))
        return {"passed": bool(r.passed), "reason": r.reason}
    except Exception as exc:  # noqa: BLE001
        logger.warning("regime_explainer: %s unavailable (%s)", check_name, exc)
        return None


def _size_down_mode() -> bool:
    """True when HMM_REGIME_GATE_MODE is size_down; unreadable -> False (block wording)."""
    return _setting("HMM_REGIME_GATE_MODE") == "size_down"


def _hmm_section(f: Mapping[str, Any], live: LiveRegime, dto: Any) -> Dict[str, Any]:
    p = f["hmm_risk_on_probability"]
    thr = _finite(_setting("HMM_RISK_OFF_BLOCK_THRESHOLD"))
    risk_off = (1.0 - p) if p is not None else None
    blocked: Optional[bool] = None
    if p is None:
        arithmetic = ("HMM risk-on probability unavailable: the daemon's hmm_regime gate SKIPS "
                      "(passes) this check when the probability is unavailable; the agentic "
                      "preflight's regime check (when enabled) vetoes BUYs instead.")
    elif thr is None:
        arithmetic = "HMM_RISK_OFF_BLOCK_THRESHOLD unavailable"
    else:
        over = risk_off > thr  # the gate's own comparison (strict >)
        if over and _size_down_mode():
            # HMM_REGIME_GATE_MODE=size_down: the gate passes and the BUY is
            # sized by the floored regime multiplier instead (risk_gate.py).
            blocked = False
            arithmetic = (f"risk-off {risk_off:.3f} = 1 - risk-on {p:.3f} > block threshold "
                          f"{thr:.2f}, but HMM_REGIME_GATE_MODE=size_down -> new BUYs allowed at "
                          f"reduced size (regime multiplier floor "
                          f"{_fmt(_finite(_setting('HMM_BEAR_MIN_SIZE_MULTIPLIER')), 2)})")
        else:
            blocked = over
            arithmetic = (f"risk-off {risk_off:.3f} = 1 - risk-on {p:.3f} "
                          f"{'>' if blocked else '<='} block threshold {thr:.2f} -> new BUYs "
                          f"{'BLOCKED' if blocked else 'allowed'} by the hmm_regime gate")
    return {
        "risk_on_probability": p,
        "risk_off_probability": round(risk_off, 6) if risk_off is not None else None,
        "dominant_state": f["hmm_regime_state"],
        # ``as_of`` kept for compatibility: it is the wall clock, same as computed_at.
        "as_of": live.computed_at,
        "computed_at": live.computed_at,
        **data_freshness(live),
        "source": live.source,
        "read_error": live.error,
        "note": ("Fresh HMM fit in this process; the daemon's detector refits at most every "
                 f"HMM_RETRAIN_FREQ_DAYS={_setting('HMM_RETRAIN_FREQ_DAYS')} days, so its number "
                 "can differ."),
        "risk_gate": {
            "check": "hmm_regime",
            "block_threshold": thr,
            "buys_blocked": blocked,
            "arithmetic": arithmetic,
            "gate_verdict": _gate_verdict("hmm_regime_check", dto, "SPY"),
            "runs_when": "only when the daemon builds the execution queue (about hourly)",
        },
    }


def _regime_section(f: Mapping[str, Any]) -> Dict[str, Any]:
    down = _finite(_setting("HMM_RISK_ON_DOWNGRADE_THRESHOLD"))
    rules, market, p = f["rules_based_regime"], f["market_regime"], f["hmm_risk_on_probability"]
    downgraded = (rules == "RISK ON" and market == "NEUTRAL") if rules and market else None
    if f["macro_data_unavailable"]:
        why = "macro data unavailable: the DTO fails closed to RECESSION (not a measurement)"
    elif downgraded:
        why = (f"rules say RISK ON but HMM risk-on {_fmt(p)} < HMM_RISK_ON_DOWNGRADE_THRESHOLD "
               f"{_fmt(down, 2)} -> downgraded to NEUTRAL")
    elif market is None:
        why = UNAVAILABLE
    else:
        why = f"rules-based regime {rules}; no HMM downgrade"
    return {"market_regime": market, "rules_based_regime": rules,
            "hmm_downgrade_applied": downgraded, "hmm_downgrade_threshold": down, "explanation": why}


def _sizing_section(f: Mapping[str, Any], dto: Any) -> Dict[str, Any]:
    disabled_list = _setting("DISABLED_SIGNAL_MODULES") or []
    disabled = "regime_multiplier" in set(disabled_list)
    multiplier: Optional[float] = None
    # Kept for the report's shape: there is no neutral stand-in any more
    # (2026-11). False for a measured multiplier, None when there is none.
    is_default: Optional[bool] = None
    # True when the live reading has no HMM probability: the multiplier is
    # unmeasured and size_position() sizes new entries at 0 (operator
    # decision, 2026-11; it used to read as a neutral 1.0, i.e. full size).
    zero_new_entries: Optional[bool] = None
    why: str
    if dto is None:
        why = "live read failed: multiplier unavailable"
    else:
        # Computed the same way whether or not the module is disabled: the
        # registry (signals/registry.py::compute_all) runs every module, the
        # aggregator only drops a DISABLED module's score/meta-label
        # contribution, and strategy_engine.py reads
        # outputs['regime_multiplier'].confidence for sizing with no disabled
        # check (pinned by tests/test_vectorized_signal_parity.py::
        # test_regime_multiplier_readable_from_vectorized_outputs_even_when_disabled).
        try:
            from signals.regime_multiplier import RegimeMultiplierSignal
            out = RegimeMultiplierSignal().compute(None, SimpleNamespace(macro=dto))
            multiplier = _finite(out.confidence)
            is_default = False if multiplier is not None else None
            zero_new_entries = multiplier is None
            why = f"with this live reading: {out.explanation}"
        except Exception as exc:  # noqa: BLE001
            why = f"regime multiplier unavailable ({type(exc).__name__}: {exc})"
        if disabled:
            why += (" regime_multiplier is in DISABLED_SIGNAL_MODULES, but that only removes its "
                    "score weight and meta-label input in the aggregator; the module "
                    "is still computed and strategy_engine.py still applies this multiplier to "
                    "the Kelly Target.")
    return {
        "regime_multiplier": multiplier,
        "multiplier_is_default": is_default,
        "new_entries_sized_at_zero": zero_new_entries,
        "module_disabled": disabled,
        "explanation": why,
        "applies_to": ("StrategyEngine's Kelly Target (sizing/position_sizer.py::size_position: "
                       "pre-regime weight x regime multiplier x meta-label, re-clamped), which the "
                       "paper BrokerExecutionStep trades."),
        "not_applied_to": ("The Robinhood queue's BUY dollars: execution/queue_builder.py sizes them "
                           "as main-account equity x engine/advisory.py's suggested_position_pct "
                           "(its own Kelly), capped at ROBINHOOD_MAX_NOTIONAL_PER_ORDER. The HMM "
                           "reaches that queue through the hmm_regime gate, and, in "
                           "HMM_REGIME_GATE_MODE=size_down above the block threshold, through "
                           "engine/advisory.py multiplying that percentage by the same floored "
                           "multiplier."),
    }


def _kill_switch_section(f: Mapping[str, Any], dto: Any) -> Dict[str, Any]:
    global_active: Optional[bool]
    try:
        from execution.kill_switch import GlobalKillSwitch
        global_active = bool(GlobalKillSwitch().is_active())
    except Exception as exc:  # noqa: BLE001
        logger.warning("regime_explainer: global kill switch unreadable (%s)", exc)
        global_active = None
    gate_enabled = _setting("MACRO_REGIME_GATE_ENABLED")
    return {
        "macro_kill_switch_active": f["macro_kill_switch"],
        "macro_regime_gate_enabled": bool(gate_enabled) if gate_enabled is not None else None,
        "macro_data_unavailable": f["macro_data_unavailable"],
        "inputs": {"vix": f["vix"], "sahm_rule": f["sahm_rule"],
                   "yield_curve_10y_2y": f["yield_curve_10y_2y"], "high_yield_oas": f["high_yield_oas"]},
        "inputs_note": ("Thresholds live in dto_models.py::MacroEconomicDTO.killSwitch. When macro "
                        "data is unavailable the inputs are substituted defaults, so they are shown "
                        "as unavailable and the kill switch fails closed (active)."),
        "gate_verdict": _gate_verdict("macro_kill_switch_check", dto, "SPY"),
        "global_kill_switch_active": global_active,
        # The observation date behind each FRED input (None = a substituted
        # placeholder, or not reported by this build): FRED publishes with a
        # lag (UNRATE is monthly), so "computed_at" is not the data's date.
        "inputs_as_of": _macro_inputs_as_of(dto),
    }


def _macro_inputs_as_of(dto: Any) -> Optional[Dict[str, Optional[str]]]:
    """The DTO's FRED observation dates, passed through unchanged.

    ``MacroEconomicDTO.__init__`` is the single normaliser of
    ``macro_data_as_of`` (``Dict[str, Optional[str]]`` or None); this only
    copies it. The Mapping check stays because ``dto`` can be None, a test
    fake or an older object without the attribute -> None ("unavailable").
    """
    raw = getattr(dto, "macro_data_as_of", None) if dto is not None else None
    return dict(raw) if isinstance(raw, Mapping) else None


def _preflight_section(regime_now: Any) -> Dict[str, Any]:
    from execution import agentic_preflight as ap
    enabled = _setting("AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED")
    thr = _finite(_setting("HMM_RISK_OFF_BLOCK_THRESHOLD"))
    flip = _finite(_setting("HMM_RISK_ON_DOWNGRADE_THRESHOLD"))
    level = ap.regime_level_reasons(regime_now, thr)
    return {
        "setting": "AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED",
        "enabled": bool(enabled) if enabled is not None else None,
        "block_threshold": thr,
        "flip_threshold": flip,
        "buy_vetoes_from_live_reading": level,
        "plus_per_intent": ("regime_flipped_risk_off when the live regime ranks more risk-off than the "
                            "intent's context.regime; regime_flip_unverifiable when either is missing"),
        "sells": "never vetoed by this check",
    }


def _snapshot_section(out_dir: Optional[Path]) -> Dict[str, Any]:
    snap, status = _read_json(out_dir / "state_snapshot.json" if out_dir else None)
    if not isinstance(snap, Mapping):
        return {"available": False,
                "status": status if status != "ok" else "unreadable: top-level JSON is not an object"}
    return {
        "available": True,
        "status": "ok",
        "timestamp": snap.get("timestamp"),
        "market_regime": snap.get("market_regime"),
        "hmm_risk_on_probability": _prob(snap.get("hmm_risk_on_probability")),
        "hmm_regime_state": snap.get("hmm_regime_state"),
        "macro_kill_switch": snap.get("macro_kill_switch"),
        "note": "the daemon's last cycle as written to state_snapshot.json (null = not written)",
    }


def _symbol_section(symbol: str, out_dir: Optional[Path], regime_now: Any) -> Dict[str, Any]:
    from execution import agentic_preflight as ap
    sym = symbol.strip().upper()
    queue, queue_status = _read_json(out_dir / "execution_queue.json" if out_dir else None)
    if queue_status == "ok" and not isinstance(queue, Mapping):
        queue_status = "unreadable: top-level JSON is not an object"
    result: Dict[str, Any] = {"symbol": sym, "queue_available": isinstance(queue, Mapping),
                              "queue_status": queue_status}
    snap, snap_status = _read_json(out_dir / "state_snapshot.json" if out_dir else None)
    result["snapshot_status"] = snap_status
    row = None
    if isinstance(snap, Mapping):
        row = next((s for s in snap.get("signals") or []
                    if isinstance(s, Mapping) and str(s.get("symbol", "")).upper() == sym), None)
    result["snapshot_sizing"] = None if row is None else {
        "action": row.get("action"),
        "regime_multiplier": _finite(row.get("regime_multiplier")),
        "kelly_target_pre_regime": _finite(row.get("kelly_target_pre_regime")),
        "kelly_target_post_regime": _finite(row.get("kelly_target_post_regime")),
        "sizing_binding_constraint": row.get("sizing_binding_constraint"),
    }
    if not isinstance(queue, Mapping):
        result["intents"] = []
        result["summary"] = [f"execution_queue.json {queue_status}"]
        return result
    pre, pre_status = ap.read_preflight_for_queue_detailed(queue, out_dir)  # never raises
    result["preflight_status"] = pre_status
    verdicts = {str(v.get("client_order_id")): v for v in ((pre or {}).get("verdicts") or [])
                if isinstance(v, Mapping)}
    cap = _finite(queue.get("max_notional_per_order"))
    thr = _finite(_setting("HMM_RISK_OFF_BLOCK_THRESHOLD"))
    flip = _finite(_setting("HMM_RISK_ON_DOWNGRADE_THRESHOLD"))
    intents: List[Dict[str, Any]] = []
    for it in queue.get("intents") or []:
        if not isinstance(it, Mapping) or str(it.get("symbol", "")).upper() != sym:
            continue
        ctx = it.get("context") if isinstance(it.get("context"), Mapping) else {}
        side = str(it.get("side") or "").lower()
        tn = _finite(it.get("target_notional"))
        lines: List[str] = []
        if side == "buy":
            capped = tn is not None and cap is not None and tn >= cap - 1e-9
            lines.append(
                f"BUY sized ${_fmt(tn, 2)} = main-account equity x the advisory's suggested_position_pct"
                + (f", capped at max_notional_per_order ${cap:.2f} (the cap bound)" if capped else
                   (f", under the ${cap:.2f} cap" if cap is not None else ""))
                + "; the HMM regime multiplier is not part of this amount.")
        gate_reasons = [str(r) for r in (it.get("gate_reasons") or [])]
        if it.get("gate_allowed") is True:
            lines.append(f"Passed the daemon's risk gate when queued ({queue.get('generated_at')}).")
        else:
            lines.append("Blocked by the daemon's risk gate when queued: "
                         + ("; ".join(gate_reasons) if gate_reasons else "no reason recorded"))
        v = verdicts.get(str(it.get("client_order_id")))
        if v is not None:
            lines.append("Agentic preflight: " + ("passed" if v.get("passed") else
                         "vetoed: " + ", ".join(str(r) for r in (v.get("reasons") or [])
                                                or (pre or {}).get("run_blockers") or [])))
        now_reasons = (ap.regime_veto_reasons(ctx, regime_now, block_threshold=thr, flip_threshold=flip)
                       if side == "buy" else [])
        if side == "buy":
            lines.append(f"Regime decision-time {ctx.get('regime') or UNAVAILABLE} -> now "
                         f"{regime_now.market_regime or UNAVAILABLE}; the preflight regime check "
                         + ("would veto: " + ", ".join(now_reasons) if now_reasons else "would pass")
                         + ".")
        intents.append({
            "client_order_id": it.get("client_order_id"),
            "side": side, "action": it.get("action"),
            "target_notional": tn, "conviction": _finite(it.get("conviction")),
            "gate_allowed": it.get("gate_allowed"), "gate_reasons": gate_reasons,
            "allow_place": it.get("allow_place"),
            "regime_at_decision": ctx.get("regime"),
            "decision_price": _finite(ctx.get("decision_price")),
            "sizing_binding_constraint": ctx.get("sizing_binding_constraint"),
            "preflight_verdict": None if v is None else {"passed": v.get("passed"),
                                                         "reasons": v.get("reasons")},
            "regime_check_now": now_reasons if side == "buy" else None,
            "explanation": lines,
        })
    result["queue_generated_at"] = queue.get("generated_at")
    result["queue_mode"] = queue.get("mode")
    result["preflight_available"] = pre is not None
    result["intents"] = intents
    if not intents:
        result["summary"] = [f"no queued intent for {sym} in the queue generated at "
                             f"{queue.get('generated_at')}"]
    sz = result["snapshot_sizing"]
    if sz and sz.get("regime_multiplier") is not None:
        result.setdefault("summary", []).append(
            f"Paper pipeline sizing (last snapshot): Kelly Target pre-regime "
            f"{_fmt(sz['kelly_target_pre_regime'], 4)}, regime multiplier "
            f"{_fmt(sz['regime_multiplier'])}, post-regime {_fmt(sz['kelly_target_post_regime'], 4)}.")
    return result


# ---------------------------------------------------------------------------
# Public entry points
# ---------------------------------------------------------------------------

def explain(*, symbol: Optional[str] = None, output_dir: Optional[Any] = None,
            live: Optional[LiveRegime] = None,
            reader: Optional[Callable[[], LiveRegime]] = None) -> Dict[str, Any]:
    """The whole report as a JSON-safe dict. Never raises.

    ``live`` is a reading already taken; otherwise ``reader`` (default
    :func:`read_live_regime`, looked up at call time) takes one.
    """
    if live is None:
        try:
            live = (reader or read_live_regime)()
        except Exception as exc:  # noqa: BLE001
            live = LiveRegime(datetime.now(timezone.utc).isoformat(), None, f"{type(exc).__name__}: {exc}")
    dto = live.dto
    f = regime_fields(dto)
    regime_now = live_regime_now(live)
    out_dir = _output_dir(output_dir)
    report: Dict[str, Any] = {"computed_at": live.computed_at, "data_as_of": live.data_as_of}
    sections = (
        ("hmm", lambda: _hmm_section(f, live, dto)),
        ("regime", lambda: _regime_section(f)),
        ("sizing", lambda: _sizing_section(f, dto)),
        ("macro_kill_switch", lambda: _kill_switch_section(f, dto)),
        ("agentic_preflight_regime_check", lambda: _preflight_section(regime_now)),
        ("last_cycle_snapshot", lambda: _snapshot_section(out_dir)),
    )
    for name, build in sections:
        try:
            report[name] = build()
        except Exception as exc:  # noqa: BLE001 -- one broken section never hides the rest
            logger.warning("regime_explainer: section %s failed (%s)", name, exc)
            report[name] = {"error": f"{type(exc).__name__}: {exc}"}
    if symbol:
        try:
            report["symbol"] = _symbol_section(symbol, out_dir, regime_now)
        except Exception as exc:  # noqa: BLE001
            report["symbol"] = {"symbol": symbol.upper(), "error": f"{type(exc).__name__}: {exc}"}
    report["wording"] = WORDING_NOTE
    return report


def render_text(report: Mapping[str, Any]) -> str:
    """Plain-text rendering of :func:`explain`'s report."""
    def g(section: str) -> Mapping[str, Any]:
        s = report.get(section)
        return s if isinstance(s, Mapping) else {}

    hmm, reg, siz, ks = g("hmm"), g("regime"), g("sizing"), g("macro_kill_switch")
    pf, snap = g("agentic_preflight_regime_check"), g("last_cycle_snapshot")
    gate = hmm.get("risk_gate") if isinstance(hmm.get("risk_gate"), Mapping) else {}
    inputs = ks.get("inputs") if isinstance(ks.get("inputs"), Mapping) else {}
    lines = [f"Regime explainer (computed {report.get('computed_at')}; HMM data as of "
             f"{report.get('data_as_of') or UNAVAILABLE})", ""]
    lines.append("HMM")
    lines.append(f"  risk-on probability : {_fmt(hmm.get('risk_on_probability'))}")
    lines.append(f"  risk-off probability: {_fmt(hmm.get('risk_off_probability'))}  (= 1 - risk-on)")
    lines.append(f"  dominant state      : {hmm.get('dominant_state') or UNAVAILABLE}")
    lines.append(f"  computed / source   : {hmm.get('computed_at')} / {hmm.get('source')}")
    lines.append(f"  data as of          : {hmm.get('data_as_of') or UNAVAILABLE} "
                 f"(last SPY bar the HMM was fitted on)")
    if hmm.get("data_stale") is not False and hmm.get("freshness_note") not in (None, "no reading"):
        lines.append(f"  WARNING             : {hmm.get('freshness_note')}")
    if hmm.get("read_error"):
        lines.append(f"  read error          : {hmm.get('read_error')}")
    lines.append(f"  note                : {hmm.get('note')}")
    lines.append("Risk gate (hmm_regime)")
    lines.append(f"  {gate.get('arithmetic')}")
    lines.append(f"  runs {gate.get('runs_when')}")
    lines.append("Regime")
    lines.append(f"  market regime: {reg.get('market_regime') or UNAVAILABLE}  "
                 f"(rules-based: {reg.get('rules_based_regime') or UNAVAILABLE})")
    lines.append(f"  {reg.get('explanation')}")
    lines.append("Sizing")
    mult = _fmt(siz.get("regime_multiplier"))
    if siz.get("new_entries_sized_at_zero"):
        mult += " (HMM unavailable: unmeasured, new entries sized at 0)"
    if siz.get("module_disabled"):
        mult += " (module disabled for scoring only; sizing still applies it)"
    lines.append(f"  regime multiplier: {mult}  ({siz.get('explanation')})")
    lines.append(f"  applies to: {siz.get('applies_to')}")
    lines.append(f"  not applied to: {siz.get('not_applied_to')}")
    lines.append("Macro kill switch")
    lines.append(f"  active: {ks.get('macro_kill_switch_active')}  gate enabled "
                 f"(MACRO_REGIME_GATE_ENABLED): {ks.get('macro_regime_gate_enabled')}  "
                 f"macro data unavailable: {ks.get('macro_data_unavailable')}")
    lines.append(f"  VIX {_fmt(inputs.get('vix'), 2)}  Sahm {_fmt(inputs.get('sahm_rule'), 2)}  "
                 f"10y-2y {_fmt(inputs.get('yield_curve_10y_2y'), 2)}  "
                 f"HY OAS {_fmt(inputs.get('high_yield_oas'), 2)}")
    ks_as_of = ks.get("inputs_as_of")
    if isinstance(ks_as_of, Mapping) and ks_as_of:
        lines.append("  FRED data as of: " + ", ".join(
            f"{k} {v or UNAVAILABLE}" for k, v in sorted(ks_as_of.items())))
    else:
        lines.append(f"  FRED data as of: {UNAVAILABLE}")
    gv = ks.get("gate_verdict")
    if isinstance(gv, Mapping):
        lines.append(f"  gate: {'pass' if gv.get('passed') else 'BLOCK'} — {gv.get('reason')}")
    lines.append(f"  global kill switch active: {ks.get('global_kill_switch_active')}")
    lines.append("Agentic preflight regime check")
    lines.append(f"  {pf.get('setting')} = {pf.get('enabled')}; live-reading BUY vetoes: "
                 f"{pf.get('buy_vetoes_from_live_reading') or 'none'}")
    lines.append("Last daemon cycle (state_snapshot.json)")
    if snap.get("available"):
        lines.append(f"  {snap.get('timestamp')}: regime {snap.get('market_regime')}, HMM risk-on "
                     f"{_fmt(snap.get('hmm_risk_on_probability'))}, state {snap.get('hmm_regime_state')}")
    else:
        lines.append(f"  unavailable ({snap.get('status') or 'unknown'})")
    sym = report.get("symbol")
    if isinstance(sym, Mapping):
        lines.append(f"Symbol {sym.get('symbol')}")
        for it in sym.get("intents") or []:
            lines.append(f"  {str(it.get('side')).upper()} {it.get('client_order_id')}:")
            lines.extend(f"    - {line}" for line in it.get("explanation") or [])
        lines.extend(f"  {line}" for line in sym.get("summary") or [])
        if sym.get("error"):
            lines.append(f"  error: {sym.get('error')}")
    lines.append("")
    lines.append(str(report.get("wording")))
    return "\n".join(lines)


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Explain the live HMM regime, the risk gate's HMM block, "
                                             "sizing's regime multiplier and the macro kill switch.")
    ap.add_argument("--symbol", help="also explain this symbol's queued intent(s)")
    ap.add_argument("--json", action="store_true", help="print JSON instead of text")
    ap.add_argument("--output-dir", help="override $OUTPUT_DIR (queue, preflight, snapshot)")
    args = ap.parse_args(argv)
    report = explain(symbol=args.symbol, output_dir=args.output_dir)
    print(json.dumps(report, indent=2, sort_keys=True, default=str) if args.json else render_text(report))
    return 0


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
