"""Tier 8 gated, dry-run EQUITY execution-queue builder (Robinhood MCP bridge). Emits output/execution_queue.json for a Claude Code agent to consume, gating each OrderIntent through PreTradeRiskGate + GlobalKillSwitch in dry-run. Writes nothing in 'off' mode; allow_place is structurally False unless mode=='live' AND the gate passes AND the kill switch is clear AND a notional cap is set. Never contacts a broker."""

# =============================================================================
# MODULE: EXECUTION QUEUE BUILDER  (Tier 8 — Robinhood execution bridge)
# File: execution/queue_builder.py
#
# This module lives INSIDE the sanctioned `execution/` order-code zone.  It is
# the seam between the headless advisory pipeline and the Robinhood Trading MCP:
# the pipeline cannot call MCP tools (those are LLM-agent tools), so instead it
# emits a GATED, DRY-RUN list of proposed order INTENTS to
# `output/execution_queue.json`.  A separate Claude Code agent reads that file
# and is the only actor that ever calls the MCP `review_equity_order` /
# `place_equity_order` tools.
#
# This module NEVER contacts a broker and NEVER places an order.  It only:
#   1. Translates actionable advisory Recommendations into `OrderIntent`s.
#   2. Runs them through the existing `PreTradeRiskGate` + `GlobalKillSwitch`
#      (the same decision stack the pipeline's paper broker path uses), in dry-run.
#   3. Writes the gated queue to disk — but ONLY when the execution mode is
#      `review` or `live`.  In the default `off` mode nothing is written.
#
# Safety invariant: `allow_place` is computed here as
#       mode == "live"  AND  gate passed  AND  kill switch clear
#       AND  a per-order notional cap is configured.
# It is therefore STRUCTURALLY False in every non-live posture.  The downstream
# agent treats `allow_place=false` as "preview only".
#
# Function names here deliberately avoid the order-submission tokens the
# repo-wide AST guard (`tests/test_pipeline_smoke.py::TestNoOrderFunctions`)
# forbids — there is no `place_*` / `submit_order` / `*_order` definition.
#
# Order type: MARKET by default.  When `settings.ROBINHOOD_LIMIT_BUFFER_BPS > 0`
# every intent becomes a LIMIT order carrying `order_type="limit"` +
# `limit_offset_bps` (the configured buffer); `limit_price` stays null and is
# resolved downstream from a live MCP quote at review time (see the verbatim
# LIMIT-PRICE CONTRACT block in `_intent_dict`).  A buffer of 0 is byte-identical
# to the legacy MARKET-only behaviour (no `limit_offset_bps` key emitted).
#
# Proactive notification: `emit_execution_queue` fires an `alerting.notify()`
# push (ntfy, no-op unless ALERT_NTFY_TOPIC is set) whenever the written queue
# contains an intent the operator hasn't already been told about — so the
# operator can be pulled into the `robinhood-execution` skill from outside
# the chat window instead of having to remember to check. See
# `_notify_new_intents` below for the dedup rule.
# =============================================================================

from __future__ import annotations

import json
import logging
import math
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, ContextManager, Dict, List, Optional, Tuple

from execution.broker_base import (
    AccountSnapshot as BrokerAccountSnapshot,
    OrderIntent,
    OrderSide,
    OrderType,
    PositionSnapshot,
)
from execution.kill_switch import GlobalKillSwitch
from execution.order_manager import make_client_order_id
from execution.risk_gate import ACCOUNT_LEVEL_CHECKS, PreTradeRiskGate, RiskContext
from execution.agentic_preflight import DECISION_PRICE_NOT_LIVE, UNKNOWN_SECTOR_NAMES

logger = logging.getLogger(__name__)

VALID_MODES = ("off", "review", "live")

# Single source of truth for builder thresholds (no magic numbers below).
CONFIG: Dict[str, Any] = {
    # A recommendation becomes a queued intent only at/above this conviction.
    # Mirrors the autonomous backlog siren (archived: legacy/engine/advisory_agent.py).
    "min_conviction": 0.85,
    # SELL/exit intents use their own, lower floor (operator, 2026-11-30, wiring
    # audit w173): the advisory gives an ordinary SELL conviction_sell = 0.65
    # (engine/advisory.py CONFIG), so the BUY-calibrated 0.85 dropped almost every
    # exit and RISK REDUCE never reached the queue. Never stricter than
    # ``min_conviction`` (a caller that lowers the BUY floor lowers this too):
    # see :func:`conviction_floor`.
    "min_conviction_sell": 0.65,
    # strategy_id stamped on every intent (drives the deterministic order id).
    "strategy_id": "advisory",
}

_QUEUE_FILENAME = "execution_queue.json"

# Max length of the per-intent ``rationale`` string in the emitted queue. Sized
# for the operator-facing "why" a reviewer reads before approving an order —
# NOT a terse label. A standard advisory rationale is ~120 chars, but
# RATIONALE_VERBOSITY=verbose (engine/advisory._build_rationale) appends four
# multi-part [A]/[B]/[C]/[D] sections that run 800-1500+ chars; 1200 keeps the
# common verbose case whole while bounding a pathological one. When a rationale
# does exceed this, ``_truncate_rationale`` cuts on a WORD boundary with an
# explicit "…" marker — never a silent mid-sentence chop (a silently truncated
# reason is worse than a short one).
_RATIONALE_MAX_CHARS = 1200


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def conviction_floor(action: str, config: Optional[Dict[str, Any]] = None) -> float:
    """The conviction a BUY or SELL recommendation needs to become a queued intent.

    BUY uses ``min_conviction``. SELL uses ``min_conviction_sell`` but never more
    than ``min_conviction``, so a caller that lowers the BUY floor (the composer
    passes 0.0 after filtering itself) never ends up with a stricter SELL floor.
    The single source of the floor for both :func:`build_execution_queue` and
    ``execution/compose.py``.
    """
    cfg = {**CONFIG, **(config or {})}
    buy_floor = float(cfg["min_conviction"])
    if str(action).upper() == "SELL":
        return min(buy_floor, float(cfg.get("min_conviction_sell", buy_floor)))
    return buy_floor


def _truncate_rationale(text: str, limit: int = _RATIONALE_MAX_CHARS) -> str:
    """Truncate ``text`` to at most ``limit`` chars on a WORD boundary, marking
    a real cut with a trailing "…". Never chops mid-word/mid-sentence silently.

    A cut always leaves visible evidence (the ellipsis) so a reader can tell the
    reason is incomplete rather than mistaking a truncated fragment for the whole
    thing (CONSTRAINT #4 in spirit — don't present a partial value as complete).
    """
    if len(text) <= limit:
        return text
    # Reserve one char for the ellipsis, then back up to the last whitespace so
    # we never split a word. Fall back to a hard slice if there's no space
    # (a single 1200-char token — pathological, but must still terminate).
    head = text[: limit - 1]
    cut = head.rfind(" ")
    if cut > 0:
        head = head[:cut]
    return head.rstrip() + "…"


def _f(x: Any, default: float = 0.0) -> float:
    """Coerce to a finite float; return ``default`` on failure / NaN / inf."""
    try:
        v = float(x)
        return v if math.isfinite(v) else default
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# Decision context (contract C1 in
# .claude/agentic_trading_review_fixes_implementation_plan.md)
# ---------------------------------------------------------------------------

#: Keys of every intent's ``context`` dict, in order. Each value is the real
#: value the advisory decision used, or ``None`` when that value is unavailable
#: -- never a placeholder (CONSTRAINT #4). Deliberately absent: the
#: ``regime_multiplier`` / ``meta_label_composite`` key indicators, which
#: ``engine.advisory`` defaults to 1.0 when the strategy engine did not produce
#: them, so a 1.0 there cannot be told apart from a real 1.0.
#:
#: Sources (``engine.advisory.Recommendation``):
#:   decision_price            rec.current_price/decision_price when a rec has one;
#:                             otherwise derived as forecast / (1 + forecast_30d_pct),
#:                             the exact inverse of how advisory computed the pct
#:                             from the price it used (null without a forecast)
#:   data_quality              rec.data_quality ("OK" | "STALE" | "PARTIAL")
#:   synthetic_inputs          rec.synthetic_inputs
#:   forecast_30d_pct          rec.key_indicators["forecast_30d_pct"]
#:   forecast_is_fallback      rec.key_indicators["forecast_is_fallback"] (1.0/0.0 -> bool)
#:   forecast_effects          rec.forecast_effects (F6a tags, e.g. "case_a_exit")
#:   score_components          rec.score_components (per-signal weighted contributions)
#:   buy_range / sell_range    rec.buy_range / rec.sell_range ("" -> null)
#:   suggested_exit_pct        rec.suggested_exit_pct (null unless > 0: advisory
#:                             writes 0.0 for "not a held SELL")
#:   sector                    rec.sector ("" / "Unknown" -> null)
#:   sizing_binding_constraint rec.sizing_binding_constraint
#:   regime                    the queue run's macro DTO ``market_regime`` (null
#:                             when the DTO is missing or flags data_unavailable,
#:                             whose fail-closed "RECESSION" is not a measurement)
#:   news_sentiment            rec.key_indicators["news_sentiment"]
#:   price_source, price_as_of  rec.price_source ("live_quote" | "bar_close" | ...) and the
#:                             bar's date for "bar_close"; INFORMATIONAL ONLY. The trader and the
#:                             preflight size qty and set limit_price from a live Robinhood quote,
#:                             never from this. (decision_price, buy_range and forecast_30d_pct
#:                             are derived from the advisory's price, so for a "bar_close" rec they
#:                             are bar-based: only the preflight's 3% drift veto reads
#:                             decision_price.) Null on a source file written before these keys.
#:                             Not informational for placement since batch review 16: an
#:                             intent whose price_source is not "live_quote" (null included)
#:                             is never allow_place (``decision_price_not_live``).
CONTEXT_KEYS: Tuple[str, ...] = (
    "decision_price",
    "data_quality",
    "synthetic_inputs",
    "forecast_30d_pct",
    "forecast_is_fallback",
    "forecast_effects",
    "score_components",
    "buy_range",
    "sell_range",
    "suggested_exit_pct",
    "sector",
    "sizing_binding_constraint",
    "regime",
    "news_sentiment",
    "price_source",
    "price_as_of",
)

_DATA_QUALITY_VALUES = ("OK", "STALE", "PARTIAL")
# Shared with the Agentic preflight (the consumer of ``symbol_sectors``): one rule.
_UNKNOWN_SECTORS = tuple(sorted(UNKNOWN_SECTOR_NAMES))


def _opt_num(x: Any) -> Optional[float]:
    """A finite float (numpy scalars included), or ``None``. Bools are not numbers here."""
    if x is None or isinstance(x, bool):
        return None
    try:
        v = float(x)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _opt_str(x: Any, *, unknown: Tuple[str, ...] = ("",)) -> Optional[str]:
    if not isinstance(x, str):
        return None
    s = x.strip()
    return None if s.lower() in unknown else s


def normalize_symbol_sectors(recs: Any) -> Dict[str, Optional[str]]:
    """``{SYMBOL: sector-or-None}`` from objects with ``.symbol``/``.sector``.

    Same null rule as the per-intent ``context.sector`` (``_UNKNOWN_SECTORS`` ->
    ``None``). Used by ``AgenticQueueStep`` over EVERY recommendation (HOLDs
    included) so the Agentic preflight can resolve the sector of held names.
    """
    out: Dict[str, Optional[str]] = {}
    for rec in recs or []:
        sym = getattr(rec, "symbol", None)
        if not isinstance(sym, str) or not sym.strip():
            continue
        out[sym.strip().upper()] = _opt_str(getattr(rec, "sector", None), unknown=_UNKNOWN_SECTORS)
    return out


def _json_safe(value: Any) -> Any:
    """Recursively make ``value`` strict-JSON safe: NaN/inf -> None, numpy
    scalars -> Python, tuples/sets -> lists, dict keys -> str."""
    if value is None or isinstance(value, (bool, str)):
        return value
    if isinstance(value, dict):
        return {str(k): _json_safe(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_json_safe(v) for v in value]
    item = getattr(value, "item", None)  # numpy scalar
    if callable(item) and not isinstance(value, (int, float)):
        try:
            value = item()
        except Exception:
            return None
        if isinstance(value, (bool, str)) or value is None:
            return value
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    return None  # anything else is not a value a JSON reader can trust


def _decision_price(rec: Any, key_indicators: Dict[str, Any]) -> Optional[float]:
    for attr in ("decision_price", "current_price"):
        p = _opt_num(getattr(rec, attr, None))
        if p is not None and p > 0:
            return round(p, 4)
    forecast = _opt_num(getattr(rec, "forecast", None))
    pct = _opt_num(key_indicators.get("forecast_30d_pct"))
    if forecast is None or forecast <= 0 or pct is None or (1.0 + pct) <= 1e-12:
        return None
    return round(forecast / (1.0 + pct), 4)


def _regime(macro_dto: Any) -> Optional[str]:
    if macro_dto is None or bool(getattr(macro_dto, "data_unavailable", False)):
        return None
    try:
        return _opt_str(getattr(macro_dto, "market_regime", None))
    except Exception:
        return None


def build_decision_context(rec: Any, *, macro_dto: Any = None) -> Dict[str, Any]:
    """The intent's ``context`` dict (keys :data:`CONTEXT_KEYS`), JSON-safe.

    A rec that already carries a ``context`` dict (a composed intent that
    passed the advisory decision through ``execution.compose``) has it
    re-sanitised and keyed to :data:`CONTEXT_KEYS`, with ``regime`` filled from
    ``macro_dto`` when it is null. Otherwise the context is read off an
    ``engine.advisory.Recommendation``-shaped rec. Every missing value is null.
    """
    carried = getattr(rec, "context", None)
    if isinstance(carried, dict):
        ctx = {k: _json_safe(carried.get(k)) for k in CONTEXT_KEYS}
        if ctx["regime"] is None:
            ctx["regime"] = _regime(macro_dto)
        return ctx

    ki = getattr(rec, "key_indicators", None)
    ki = ki if isinstance(ki, dict) else {}

    dq = getattr(rec, "data_quality", None)
    synthetic = getattr(rec, "synthetic_inputs", None)
    fb = _opt_num(ki.get("forecast_is_fallback"))
    effects = getattr(rec, "forecast_effects", None)
    components = getattr(rec, "score_components", None)
    score_components: Optional[Dict[str, float]] = None
    if isinstance(components, dict):
        score_components = {
            str(k): round(v, 6)
            for k, v in ((k, _opt_num(v)) for k, v in components.items())
            if v is not None
        } or None
    exit_pct = _opt_num(getattr(rec, "suggested_exit_pct", None))

    ctx: Dict[str, Any] = {
        "decision_price": _decision_price(rec, ki),
        "data_quality": dq if dq in _DATA_QUALITY_VALUES else None,
        "synthetic_inputs": synthetic if isinstance(synthetic, bool) else None,
        "forecast_30d_pct": _opt_num(ki.get("forecast_30d_pct")),
        "forecast_is_fallback": None if fb is None else bool(fb >= 0.5),
        "forecast_effects": (
            [str(e) for e in effects] if isinstance(effects, (list, tuple)) else None
        ),
        "score_components": score_components,
        "buy_range": _opt_str(getattr(rec, "buy_range", None)),
        "sell_range": _opt_str(getattr(rec, "sell_range", None)),
        "suggested_exit_pct": exit_pct if exit_pct is not None and exit_pct > 0 else None,
        "sector": _opt_str(getattr(rec, "sector", None), unknown=_UNKNOWN_SECTORS),
        "sizing_binding_constraint": _opt_str(getattr(rec, "sizing_binding_constraint", None)),
        "regime": _regime(macro_dto),
        "news_sentiment": _opt_num(ki.get("news_sentiment")),
        "price_source": _opt_str(getattr(rec, "price_source", None)),
        "price_as_of": _opt_str(getattr(rec, "price_as_of", None)),
    }
    return _json_safe(ctx)


def _exit_fraction(rec: Any, decision_context: Dict[str, Any]) -> Optional[float]:
    """The advisory's suggested fraction of the held position to sell, or None."""
    v = _opt_num(getattr(rec, "suggested_exit_pct", None))
    if v is None or v <= 0:
        v = _opt_num(decision_context.get("suggested_exit_pct"))
    return v if v is not None and v > 0 else None


def _resolve_mode(mode: Optional[str]) -> str:
    """Return a validated execution mode, falling back to settings, then ``off``."""
    if mode is None:
        try:
            from settings import settings  # local import — avoid import cycle
            mode = getattr(settings, "ROBINHOOD_EXECUTION_MODE", "off")
        except Exception:
            mode = "off"
    m = str(mode or "").strip().lower()
    return m if m in VALID_MODES else "off"


def _max_notional() -> float:
    try:
        from settings import settings
        return max(0.0, _f(getattr(settings, "ROBINHOOD_MAX_NOTIONAL_PER_ORDER", 0.0)))
    except Exception:
        return 0.0


def _min_notional() -> float:
    """The per-BUY dollar floor (``ROBINHOOD_MIN_NOTIONAL_PER_ORDER``), >= 0; 0 = off.

    Unreadable or non-finite reads as 0 (off): a floor can only ENLARGE a
    real-money order, so a setting we cannot read must not raise anything.
    """
    try:
        from settings import settings
        value = _f(getattr(settings, "ROBINHOOD_MIN_NOTIONAL_PER_ORDER", 0.0))
        return value if math.isfinite(value) and value > 0 else 0.0
    except Exception:
        return 0.0


def _single_name_cap_pct() -> Optional[float]:
    """The advisory's single-name ceiling (``engine.advisory.CONFIG["max_single_position_pct"]``).

    Read only while the BUY floor is on (the import is heavy and the default
    queue must not change). ``None`` when unreadable, non-finite or not
    positive: the floor bound then fails CLOSED (the BUY is dropped).
    """
    try:
        from engine.advisory import CONFIG as _ADVISORY_CONFIG
        value = float(_ADVISORY_CONFIG["max_single_position_pct"])
    except Exception:
        return None
    return value if math.isfinite(value) and value > 0 else None


def _floor_binding_limit(snapshot: Any, *, floor: float, max_notional: float) -> Optional[str]:
    """Name the limit that stops ``floor`` from being affordable, or ``None`` if it fits.

    The floor may round a BUY up only when ``floor <= min(limits)`` (O1 on PR
    #1390, operator 2026-11-25), the limits being the per-order cap (when set),
    the advisory single-name cap x ``total_equity`` (the equity the BUY is sized
    from) and the snapshot's ``buying_power``. A limit we cannot read fails
    CLOSED: ``"buying_power_unknown"`` / ``"max_single_position_pct_unknown"``.
    Otherwise the tightest limit below the floor is named.
    """
    raw_bp = getattr(snapshot, "buying_power", None)
    try:
        buying_power = float(raw_bp) if raw_bp is not None else math.nan
    except (TypeError, ValueError):
        buying_power = math.nan
    if not math.isfinite(buying_power):
        return "buying_power_unknown"
    pct_cap = _f(_single_name_cap_pct(), math.nan)
    if not math.isfinite(pct_cap) or pct_cap <= 0:
        return "max_single_position_pct_unknown"
    limits = [("max_single_position_pct", pct_cap * _f(getattr(snapshot, "total_equity", 0.0))),
              ("buying_power", buying_power)]
    if max_notional > 0:
        limits.insert(0, ("max_notional_per_order", max_notional))
    name, value = min(limits, key=lambda kv: kv[1])
    return name if floor > value else None


def _limit_buffer_bps() -> int:
    """Return the configured limit-order buffer in basis points (>=0).

    0 (default) → MARKET orders, byte-identical to the legacy behaviour.
    A positive value → LIMIT orders with a ``limit_offset_bps`` field; the actual
    limit price is resolved DOWNSTREAM by the execution skill from a live quote
    (the headless pipeline has no live price). Never negative.
    """
    try:
        from settings import settings
        return max(0, int(_f(getattr(settings, "ROBINHOOD_LIMIT_BUFFER_BPS", 0))))
    except Exception:
        return 0


def _build_risk_context(snapshot: Any, now: datetime, *, macro_dto: Optional[Any] = None) -> RiskContext:
    """Construct a best-effort `RiskContext` from the Robinhood account snapshot.

    ``macro_dto``, when supplied, populates ``RiskContext.macro`` so the
    shared ``PreTradeRiskGate`` macro checks (``macro_kill_switch_check``,
    ``stress_scenario_check``, ``hmm_regime_check``) genuinely evaluate real
    VIX/Sahm/regime state instead of unconditionally passing. A caller that
    doesn't have one yet (``None``, the default) reproduces the prior
    fail-open behaviour exactly — this is a PRE-SCREEN either way.
    Robinhood's own `review_equity_order` pre-trade warnings plus per-trade
    human confirmation are the authoritative checks downstream.
    """
    positions: List[PositionSnapshot] = []
    current_prices: Dict[str, float] = {}
    equity = _f(getattr(snapshot, "total_equity", 0.0))
    buying_power = _f(getattr(snapshot, "buying_power", 0.0))

    raw_positions = getattr(snapshot, "positions", {}) or {}
    if isinstance(raw_positions, dict):
        iterable = raw_positions.values()
    else:
        iterable = raw_positions
    for pos in iterable:
        try:
            sym = str(getattr(pos, "symbol", "")).upper()
            if not sym:
                continue
            qty = _f(getattr(pos, "quantity", 0.0))
            price = _f(getattr(pos, "current_price", 0.0))
            positions.append(PositionSnapshot(
                symbol=sym,
                qty=qty,
                avg_entry_price=_f(getattr(pos, "average_cost", 0.0)),
                market_value=_f(getattr(pos, "market_value", 0.0)),
                unrealized_pl=_f(getattr(pos, "unrealized_pl", 0.0)),
            ))
            if price > 0:
                current_prices[sym] = price
        except Exception as exc:
            logger.debug("queue_builder: skipping position in risk context (%s)", exc)

    account = BrokerAccountSnapshot(equity=equity, cash=buying_power, buying_power=buying_power)
    return RiskContext(
        macro=macro_dto,
        open_positions=positions,
        account=account,
        returns_df=None,
        start_of_day_equity=equity or None,
        is_premium_sell_strategy=False,
        current_prices=current_prices,
        timestamp=now,
    )


#: Account-level gate checks the queue does NOT run. The queue's RiskContext is
#: built from the daemon's Robinhood snapshot, which is the DEFAULT (main)
#: account, but the queue is only ever executed in the separate Agentic
#: account. Judging an Agentic order by the main account's open-position heat
#: blocked every BUY (2026-11-13, 34.78% main-account heat vs an 11% cap). The
#: Agentic preflight (execution/agentic_preflight.py) owns these against the
#: live Agentic account. See
#: docs/known_issues/rh_queue_gated_on_main_account_2026_11.md.
QUEUE_DEFERRED_CHECKS = ACCOUNT_LEVEL_CHECKS
ACCOUNT_CHECKS_OWNER = "agentic_preflight"

#: Checks :func:`gate_intent` does not run: the deferred account-level ones plus
#: ``max_order_rate``. The rate check is a SUBMISSION-rate limit (it counts an
#: order each time an intent passes), but building the queue submits nothing:
#: one shared gate evaluated every intent in a tight loop, so evaluations were
#: counted as orders and intents 11+ (the alphabetical tail) always got
#: ``allow_place=false`` ("10 orders in past 60 s", ~22 lines every cycle,
#: 2026-12-01). Placement happens later, one order at a time by the rh-trader
#: agent after a phone tap, which paces itself far below the cap. The paper
#: submission paths (main orchestrator pacer, sleeves, lab) still run the
#: check. Deliberately NOT part of ``deferred_account_checks`` in the payload:
#: it is not an account-level check and nothing defers it to a later owner.
QUEUE_SKIPPED_CHECKS = QUEUE_DEFERRED_CHECKS | frozenset({"max_order_rate"})


def gate_intent(
    intent: OrderIntent,
    context: RiskContext,
    gate: Optional[PreTradeRiskGate] = None,
) -> Tuple[bool, List[str]]:
    """Run the pre-trade risk gate for one intent, minus :data:`QUEUE_SKIPPED_CHECKS`
    (the deferred account-level checks and ``max_order_rate``).

    Returns ``(allowed, reasons)``.  ``reasons`` lists the failing checks when
    blocked, or is empty when allowed.  Any exception fails CLOSED — an intent
    whose gate could not be evaluated is never marked allowed (returns
    ``(False, ["gate_error: ..."])``).
    """
    gate = gate or PreTradeRiskGate()
    try:
        allowed, results = gate.run_all(intent, context, skip=QUEUE_SKIPPED_CHECKS)
        reasons = [f"{r.check_name}: {r.reason}" for r in results if not r.passed]
        return bool(allowed), reasons
    except Exception as exc:
        logger.warning("queue_builder: risk gate raised for %s (%s); failing closed",
                       getattr(intent, "symbol", "?"), exc)
        return False, [f"gate_error: {exc}"]


def _intent_dict(
    rec: Any,
    snapshot: Any,
    *,
    mode: str,
    kill_switch_active: bool,
    max_notional: float,
    gate: PreTradeRiskGate,
    context: RiskContext,
    now: datetime,
    min_conviction: float,
    strategy_id: str,
    min_conviction_sell: Optional[float] = None,
    limit_buffer_bps: int = 0,
    agentic_positions: Optional[Dict[str, Any]] = None,
    min_notional: float = 0.0,
    min_notional_dropped: Optional[List[Dict[str, Any]]] = None,
) -> Optional[Dict[str, Any]]:
    """Translate one Recommendation into a gated queue-intent dict, or ``None``.

    BUY  → ``qty`` is left null and ``target_notional`` (capped) is emitted; the
           execution agent computes the share count from a LIVE MCP quote at
           review time (the headless pipeline has no live price for unheld names).
    SELL → only for HELD symbols.  A FULL exit (the default, when the rec carries
           no positive ``suggested_position_pct``) emits ``qty`` = the held
           quantity and ``target_notional`` = the held market value.  A PARTIAL
           TRIM (rec carries ``suggested_position_pct > 0`` — the Pilot-follow
           rebalance signal) instead leaves ``qty`` null and emits a notional-sized
           ``target_notional`` (``equity * pct``, capped by the per-order cap AND
           the held market value); the execution agent resolves the share count
           from a live quote like a BUY and caps it at the held quantity.  A SELL
           of an unheld symbol is dropped (nothing to sell — no fabricated position).
           Every SELL carries ``exit_kind``: ``"trim"`` (the notional trim),
           ``"fraction"`` + ``exit_fraction`` (the advisory's
           ``suggested_exit_pct`` is below 1 — an ordinary SELL exits half) or
           ``"full"`` (a full exit, or a rec with no exit fraction at all).
           A SELL is also built for a symbol held only in the Agentic account
           (``agentic_positions``, contract K2; the main account wins when both
           hold it); such an intent carries ``"holding_source": "agentic"``.
           BUY sizing, ``total_equity`` and the risk context stay main-account only.
    Every intent carries ``context`` (:func:`build_decision_context`).

    A BUY sized below ``min_notional`` is rounded up to it only when the floor
    fits under every limit (:func:`_floor_binding_limit`); otherwise it returns
    ``None`` and, when ``min_notional_dropped`` is a list, appends
    ``{symbol, sized_notional, floor, binding}`` to it.
    """
    action = str(getattr(rec, "action", "")).upper()
    symbol = str(getattr(rec, "symbol", "")).upper()
    conviction = _f(getattr(rec, "conviction", 0.0))
    if not symbol or action not in ("BUY", "SELL"):
        return None
    # SELL has its own floor (w173); None = the BUY floor (the old single floor).
    floor = min_conviction
    if action == "SELL" and min_conviction_sell is not None:
        floor = min(min_conviction, min_conviction_sell)
    if conviction < floor:
        return None

    held = None
    raw_positions = getattr(snapshot, "positions", {}) or {}
    if isinstance(raw_positions, dict):
        held = raw_positions.get(symbol)
    holding_source: Optional[str] = None  # "agentic" only for an Agentic-only SELL

    side = OrderSide.BUY if action == "BUY" else OrderSide.SELL
    qty: Optional[float] = None
    target_notional: Optional[float] = None
    gate_qty = 1.0  # provisional, for the gate object only
    # The decision's own inputs, carried to the agents that act on the intent.
    decision_context = build_decision_context(rec, macro_dto=getattr(context, "macro", None))
    exit_kind: Optional[str] = None  # SELL only: "full" | "fraction" | "trim"
    exit_fraction: Optional[float] = None  # set only when exit_kind == "fraction"

    min_notional_applied = False
    sized_notional: Optional[float] = None
    if action == "BUY":
        equity = _f(getattr(snapshot, "total_equity", 0.0))
        pct = _f(getattr(rec, "suggested_position_pct", 0.0))  # fraction, e.g. 0.05
        notional = equity * pct
        # Order matters (operator, 2026-11-25): an unsized BUY (0 from fail-closed
        # sizing) drops out FIRST, so the floor never turns "do not size" into a
        # trade; then the floor rounds a small sized BUY up -- but only when the
        # floor fits under the cap, the advisory single-name cap x equity and
        # buying power (O1 on PR #1390); a BUY it cannot afford is DROPPED, not
        # rounded, so the floor never undoes the regime / meta-label shrink past
        # those limits. The hard per-order cap is applied LAST and always wins.
        # With min_notional == 0 this is the previous cap-then-drop logic
        # exactly (a cap on a positive notional stays positive).
        if notional <= 0:
            return None
        sized_notional = notional
        if min_notional > 0 and notional < min_notional:
            binding = _floor_binding_limit(snapshot, floor=min_notional,
                                           max_notional=max_notional)
            if binding is not None:
                logger.info(
                    "queue_builder: BUY %s dropped -- sized $%.2f is below the $%.2f "
                    "min-notional floor, and the floor exceeds %s",
                    symbol, notional, min_notional, binding,
                )
                if min_notional_dropped is not None:
                    min_notional_dropped.append({
                        "symbol": symbol,
                        "sized_notional": round(notional, 2),
                        "floor": min_notional,
                        "binding": binding,
                    })
                return None
            notional = min_notional
            min_notional_applied = True
        if max_notional > 0:
            notional = min(notional, max_notional)
        target_notional = round(notional, 2)
        # Provisional qty for gating only, when we happen to hold the name.
        if held is not None:
            price = _f(getattr(held, "current_price", 0.0))
            if price > 0:
                gate_qty = max(1.0, math.floor(notional / price))
    else:  # SELL
        if held is None and agentic_positions:
            # Not held in the main account: the Agentic account's own holding
            # (execution/agentic_holdings.py) makes the exit possible.
            held = agentic_positions.get(symbol)
            if held is not None:
                holding_source = "agentic"
        if held is None:
            return None  # cannot sell what is not held
        held_qty = _f(getattr(held, "quantity", 0.0))
        if held_qty <= 0:
            return None
        held_mv = _f(getattr(held, "market_value", 0.0))
        # A SELL carrying a positive `suggested_position_pct` is a PARTIAL TRIM to a
        # target notional (a Pilot-follow rebalance): size it by notional exactly
        # like a BUY — `qty` stays null and is resolved DOWNSTREAM from a live quote
        # at review time, then capped at the held quantity so a trim can never
        # oversell. A SELL with pct == 0 (every advisory RISK-REDUCE exit, whose
        # exit fraction lives on a separate field and never lands in
        # suggested_position_pct) keeps the legacy FULL-exit semantics below,
        # byte-identical to before this branch existed.
        trim_pct = _f(getattr(rec, "suggested_position_pct", 0.0))
        if trim_pct > 0:
            equity = _f(getattr(snapshot, "total_equity", 0.0))
            notional = equity * trim_pct
            if max_notional > 0:
                notional = min(notional, max_notional)
            if held_mv > 0:
                notional = min(notional, held_mv)  # never trim more than we hold
            if notional <= 0:
                return None
            qty = None  # resolved downstream, capped at held_qty (see qty contract)
            target_notional = round(notional, 2)
            exit_kind = "trim"
            price = _f(getattr(held, "current_price", 0.0))
            gate_qty = held_qty
            if price > 0:
                gate_qty = max(1.0, min(held_qty, math.floor(notional / price)))
        else:
            # Exit size (contract C1): the advisory's suggested_exit_pct says how
            # much of the HELD position to sell -- 1.0 for a Case-A full exit,
            # 0.5 for an ordinary SELL / RISK REDUCE. `qty` stays the held
            # quantity for back-compat (an older reader sells exactly `qty`);
            # `exit_kind`/`exit_fraction` tell the Agentic preflight what to
            # sell out of the Agentic account's own holding. A fraction we do
            # not know (a rec without the field) keeps the legacy full exit.
            qty = held_qty
            gate_qty = held_qty
            target_notional = round(held_mv, 2)
            fraction = _exit_fraction(rec, decision_context)
            if fraction is not None and fraction < 1.0:
                exit_kind = "fraction"
                exit_fraction = round(fraction, 4)
                target_notional = round(held_mv * fraction, 2)
            else:
                exit_kind = "full"

    # -----------------------------------------------------------------------
    # LIMIT-PRICE CONTRACT (verbatim — the robinhood-execution skill/docs copy
    # this rule as-is).  When `limit_buffer_bps > 0` every intent is a LIMIT
    # order carrying only the buffer; the ACTUAL limit price stays null here and
    # is resolved DOWNSTREAM from a LIVE MCP quote at review time (the headless
    # pipeline has no live price).  The price the skill computes MUST satisfy:
    #     BUY  limit <= quote * (1 + bps/1e4)   (never pay more than buffered up)
    #     SELL limit >= quote * (1 - bps/1e4)   (never sell below buffered down)
    # When `limit_buffer_bps == 0` the order is a MARKET order (legacy default)
    # and no `limit_offset_bps` is emitted — byte-identical to prior behaviour.
    # -----------------------------------------------------------------------
    use_limit = limit_buffer_bps > 0
    order_type = OrderType.LIMIT if use_limit else OrderType.MARKET

    # Per-intent strategy_id override (execution/compose.py): a composed rec
    # genuinely owned by a single source (advisory-alone, or exactly one
    # follow with no netting needed) carries its OWN strategy_id
    # ("advisory" / "follow-<pilot_id>") so client_order_id stays
    # byte-identical to what that source's own direct call would have
    # produced; a rec netted across multiple sources carries "composed"
    # instead. Recs with no such attribute (every existing caller — a plain
    # `Recommendation` or `FollowIntent`) fall through to the batch-level
    # `strategy_id` cfg value, unchanged from before this override existed.
    intent_strategy_id = str(getattr(rec, "strategy_id", "") or strategy_id)

    client_order_id = make_client_order_id(
        intent_strategy_id, symbol, side.value, gate_qty, timestamp=now,
    )
    intent = OrderIntent(
        strategy_id=intent_strategy_id,
        symbol=symbol,
        side=side,
        qty=gate_qty,
        order_type=order_type,
        client_order_id=client_order_id,
        dry_run=True,
        target_qty=gate_qty,
    )

    gate_allowed, gate_reasons = gate_intent(intent, context, gate)

    notional_cap_ok = max_notional > 0  # live REQUIRES a configured cap
    # Batch review 16 (operator, 2026-12-02): decision_price anchors the agentic
    # preflight's 3% drift veto. When the advisory priced this decision off a
    # stored bar close (its live quote failed, or the name was outside the
    # live-quote set and the re-evaluation's quote failed too), a stale anchor
    # can hide or invent a day's move, so the intent is never placeable; the
    # next cycle retries on a live quote. No recorded source (null) fails
    # closed the same way. Every mode shows the reason; only live places.
    price_source = decision_context.get("price_source")
    decision_price_live = price_source == "live_quote"
    if not decision_price_live:
        gate_reasons = gate_reasons + [
            f"{DECISION_PRICE_NOT_LIVE}: price_source={price_source or 'unknown'}"
        ]
    allow_place = bool(
        mode == "live"
        and gate_allowed
        and not kill_switch_active
        and notional_cap_ok
        and decision_price_live
    )
    if mode == "live" and not notional_cap_ok and "notional_cap_unset" not in gate_reasons:
        gate_reasons = gate_reasons + ["notional_cap_unset"]

    out: Dict[str, Any] = {
        "client_order_id": client_order_id,
        "symbol": symbol,
        "action": action,
        "side": side.value,
        "qty": qty,
        "target_notional": target_notional,
        **(
            # Provenance only when the floor raised this BUY, so a reviewer sees
            # the size was rounded up, from what (never a silent change, CONSTRAINT
            # #4). Absent otherwise: with the floor off the queue is byte-identical.
            {"min_notional_applied": True, "sized_notional": round(sized_notional, 2)}
            if min_notional_applied and sized_notional is not None else {}
        ),
        "order_type": order_type.value,
        # Resolved DOWNSTREAM from a live MCP quote at review time (see the
        # LIMIT-PRICE CONTRACT block above); always null in the headless queue.
        "limit_price": None,
        "conviction": round(conviction, 4),
        "gate_allowed": gate_allowed,
        "gate_reasons": gate_reasons,
        "allow_place": allow_place,
        # The operator-facing "why" a reviewer reads before approving. This USED
        # to read `rec.strategy or rec.rationale` — but an advisory Recommendation
        # carries BOTH a `strategy` label AND a `rationale` paragraph, and the
        # truthy label short-circuited the `or`, so the real reasoning (the
        # engine's plain-English "why", also written to state_snapshot.json) was
        # silently discarded at the queue boundary and every reviewed order showed
        # a bare label. Now `rationale` carries the actual reasoning; the owner
        # label moves to its own `strategy` key so nothing is lost (`strategy_id`
        # is NOT in this dict — `rationale` was the label's only home). Fall back
        # to the label only when there's genuinely no rationale text, never empty.
        "rationale": _truncate_rationale(
            str(getattr(rec, "rationale", "") or getattr(rec, "strategy", ""))
        ),
        # The strategy/owner label (advisory: "advisory"; a follow: "Follow:<id>").
        # Additive key — readers that don't know it (gui _coerce_intent) ignore it.
        "strategy": str(getattr(rec, "strategy", "")),
        # Attribution for a composed (execution/compose.py) intent: which
        # source(s) contributed to this symbol's netted claim, and their own
        # raw target notional. Always present (defaults to []) — a plain
        # Recommendation/FollowIntent carries no `.sources` attribute, so
        # every existing caller emits an empty list here, never a KeyError.
        # Additive key, same "unknown keys ignored" contract as `strategy`.
        "sources": list(getattr(rec, "sources", None) or []),
        # Populated only when advisory's presence on this symbol overrode one
        # or more follow claims (execution/compose.py's "advisory always
        # wins outright" rule) — each entry names the overridden source, its
        # own target notional, and its own real rationale, so a reviewer can
        # see BOTH sides' reasoning, not just the winning number. [] (never
        # omitted) when there was nothing to override.
        "overridden": list(getattr(rec, "overridden", None) or []),
        # The advisory decision's own inputs (keys: CONTEXT_KEYS; each null when
        # unavailable, never a default). Additive key -- readers that don't know
        # it ignore it.
        "context": decision_context,
    }
    if exit_kind is not None:
        # SELL only. "full" = exit the whole position, "fraction" = sell
        # `exit_fraction` of it, "trim" = the notional trim above (qty null).
        out["exit_kind"] = exit_kind
        if exit_kind == "fraction":
            out["exit_fraction"] = exit_fraction
    if holding_source is not None:
        # Additive, Agentic-only SELLs only: main-held intents omit the key so
        # their queue bytes are unchanged.
        out["holding_source"] = holding_source
    if use_limit:
        # Only present on LIMIT intents — absent for MARKET so buffer==0 output
        # is byte-identical to the legacy MARKET-only queue.
        out["limit_offset_bps"] = limit_buffer_bps
    return out


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------

def _warn_held_non_live_decisions(
    intents: List[Dict[str, Any]], snapshot: Any, agentic_positions: Optional[Dict[str, Any]],
) -> None:
    """One WARNING per cycle naming the held symbols whose intent was held for a non-live
    decision price (batch review 17 br002). The advisory's second pass retries and warns only
    for names outside the live-quote set; a held name priced off the bar close in the first pass
    gets neither, so its exit would sit in the queue unplaceable with no log line. This is the
    one place the hold is decided for both the direct and the composed path, so it logs once."""
    raw = getattr(snapshot, "positions", {}) or {}
    held_main = set(raw.keys()) if isinstance(raw, dict) else set()
    held_agentic = set(agentic_positions or {})
    names = sorted({
        str(i.get("symbol")) for i in intents
        if any(str(r).startswith(DECISION_PRICE_NOT_LIVE) for r in (i.get("gate_reasons") or []))
        and (i.get("side") == "SELL" or i.get("symbol") in held_main or i.get("symbol") in held_agentic)
    })
    if names:
        logger.warning(
            "queue_builder: %d held symbol(s) held for a non-live decision price (not placeable this "
            "cycle; the next cycle retries on a live quote): %s", len(names), ", ".join(names))


def build_execution_queue(
    run_result: Any,
    *,
    mode: Optional[str] = None,
    config: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    macro_dto: Optional[Any] = None,
    side_effects: bool = True,
    agentic_positions: Optional[Dict[str, Any]] = None,
    symbol_sectors: Optional[Dict[str, Optional[str]]] = None,
) -> Dict[str, Any]:
    """Build the gated execution-queue payload from a `RunResult`.

    Pure with respect to the broker — runs the risk gate + kill-switch check but
    NEVER contacts a broker or the MCP.  Returns the full payload dict (callers
    that only want the file should use `emit_execution_queue`).  Per-symbol
    failures are logged and skipped (dead-letter resilient).

    ``macro_dto``, when supplied, is threaded into the risk gate's
    ``RiskContext.macro``. When not passed explicitly, falls back to
    ``getattr(run_result, "macro_dto", None)`` — so a real `RunResult` with a
    `.macro_dto` attribute is picked up automatically even if a caller forgets
    the kwarg, matching this function's existing `getattr(run_result,
    "snapshot", None)` idiom above.

    ``side_effects=False`` (the daemon's shadow queue, step 5.2) runs the same
    gate checks but tells the gate not to send alerts or append to
    ``risk_gate_blocks.jsonl``. The payload is identical either way.

    ``agentic_positions`` (``{SYMBOL: PortfolioPosition}`` from
    ``execution.agentic_holdings.load_agentic_positions``; contract K2) lets a
    SELL be built for a symbol only the Agentic account holds. When not passed,
    ``getattr(run_result, "agentic_positions", None)`` is used; ``None``/``{}``
    is today's main-account-only behaviour.

    ``symbol_sectors`` (``{SYMBOL: sector-or-None}``; falls back to
    ``getattr(run_result, "symbol_sectors", None)``) is written as the payload's
    top-level ``symbol_sectors`` key (sorted, JSON-safe) so the Agentic preflight
    can enforce its sector limit on held names. ``None`` omits the key (today's
    bytes); an empty dict is written as ``{}``.
    """
    cfg = {**CONFIG, **(config or {})}
    resolved_mode = _resolve_mode(mode)
    now = now or datetime.now(timezone.utc)
    snapshot = getattr(run_result, "snapshot", None)
    recommendations = getattr(run_result, "recommendations", []) or []
    resolved_macro = macro_dto if macro_dto is not None else getattr(run_result, "macro_dto", None)
    if agentic_positions is None:
        agentic_positions = getattr(run_result, "agentic_positions", None)
    if not isinstance(agentic_positions, dict):
        agentic_positions = None
    if symbol_sectors is None:
        symbol_sectors = getattr(run_result, "symbol_sectors", None)
    if not isinstance(symbol_sectors, dict):
        symbol_sectors = None

    kill_switch_active = False
    try:
        kill_switch_active = GlobalKillSwitch().is_active()
    except Exception as exc:
        kill_switch_active = True
        logger.warning("queue_builder: kill-switch check failed (%s); assuming ACTIVE for safety", exc)

    max_notional = _max_notional()
    min_notional = _min_notional()
    limit_buffer_bps = _limit_buffer_bps()
    gate = PreTradeRiskGate()
    if not side_effects:
        # Set after construction (not as a constructor kwarg) so test doubles
        # that replace PreTradeRiskGate with a no-arg class keep working.
        gate.side_effects = False
    context = _build_risk_context(snapshot, now, macro_dto=resolved_macro)

    intents: List[Dict[str, Any]] = []
    # Below-floor BUYs the floor could not afford (O1); written only while the floor is on.
    min_notional_dropped: List[Dict[str, Any]] = []
    for rec in recommendations:
        try:
            d = _intent_dict(
                rec, snapshot,
                mode=resolved_mode,
                kill_switch_active=kill_switch_active,
                max_notional=max_notional,
                min_notional=min_notional,
                gate=gate,
                context=context,
                now=now,
                min_conviction=conviction_floor("BUY", cfg),
                min_conviction_sell=conviction_floor("SELL", cfg),
                strategy_id=str(cfg["strategy_id"]),
                limit_buffer_bps=limit_buffer_bps,
                agentic_positions=agentic_positions,
                min_notional_dropped=min_notional_dropped,
            )
            if d is not None:
                intents.append(d)
        except Exception as exc:
            logger.warning("queue_builder: failed to build intent for %s (%s)",
                           getattr(rec, "symbol", "?"), exc)

    _warn_held_non_live_decisions(intents, snapshot, agentic_positions)

    payload: Dict[str, Any] = {
        "generated_at": now.isoformat(),
        "mode": resolved_mode,
        "kill_switch_active": kill_switch_active,
        "max_notional_per_order": max_notional,
        # Written only when the BUY floor is on, so the default queue is byte-identical.
        **({"min_notional_per_order": min_notional,
            "min_notional_dropped": min_notional_dropped} if min_notional > 0 else {}),
        "limit_buffer_bps": limit_buffer_bps,
        "deferred_account_checks": sorted(QUEUE_DEFERRED_CHECKS),
        "account_checks_owner": ACCOUNT_CHECKS_OWNER,
        "n_intents": len(intents),
        "n_placeable": sum(1 for i in intents if i["allow_place"]),
        "intents": intents,
    }
    if symbol_sectors is not None:
        payload["symbol_sectors"] = {
            str(k): _opt_str(v, unknown=_UNKNOWN_SECTORS)
            for k, v in sorted(symbol_sectors.items(), key=lambda kv: str(kv[0]))
        }
    return payload


_NOTIFIED_FILENAME = "execution_queue_notified.json"


def _intent_notify_key(intent: Dict[str, Any]) -> str:
    """Identity used to detect a genuinely NEW (or newly-placeable) intent.

    Deliberately excludes ``client_order_id``: that id is bucketed by a 60s
    timestamp (`execution.order_manager.make_client_order_id`), so it changes
    every cycle even for an unchanged recommendation — keying on it would push
    a duplicate notification on every `--interval` tick. Including
    ``allow_place`` means a recommendation that was blocked and later clears
    the gate (or the kill switch is lifted) is treated as notify-worthy again.
    """
    return f"{intent.get('symbol')}:{intent.get('side')}:{intent.get('allow_place')}"


_NOTIFIED_STATE_DEFAULTS: Dict[str, Any] = {
    "keys": [],
    "last_notified_at": None,
    "last_notified_title": None,
    "last_notified_count": None,
    "last_notified_priority": None,
}


def _load_notified_state(path: Path) -> Dict[str, Any]:
    """Read the notify-dedup sidecar; tolerant of missing/corrupt/legacy files.

    The Pilots API's `shared/robinhood_execution_panel.py` reads this same file
    (read-only) to render a "last notification sent" indicator, so its schema
    is a small public contract, not purely internal state.
    """
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(raw, list):  # pre-GUI-indicator format: a bare key list
            return {**_NOTIFIED_STATE_DEFAULTS, "keys": raw}
        if isinstance(raw, dict):
            return {**_NOTIFIED_STATE_DEFAULTS, **raw}
    except Exception:
        pass
    return dict(_NOTIFIED_STATE_DEFAULTS)


def _save_notified_state(path: Path, state: Dict[str, Any]) -> None:
    try:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(state, sort_keys=True), encoding="utf-8")
        tmp.replace(path)
    except Exception as exc:
        logger.debug("queue_builder: failed to persist notified-state sidecar (%s)", exc)


def _notify_new_intents(payload: Dict[str, Any], output_dir: Path) -> None:
    """Push an ntfy notification when the queue holds a genuinely new intent.

    Best-effort and silent: `alerting.notify` is itself a no-op when
    `ALERT_NTFY_TOPIC` is unset, and any failure here is caught so a notification
    problem can never affect whether the queue file itself was written. When a
    push is attempted, records `last_notified_at`/`title`/`count`/`priority`
    in the sidecar (timestamped from `payload["generated_at"]`, this build's
    own clock) so the webapp can show "last notification sent" without needing
    its own timer.
    """
    intents = payload.get("intents") or []
    if not intents:
        return
    try:
        from alerting import notify
    except Exception as exc:
        logger.debug("queue_builder: alerting import failed (%s); skipping notify", exc)
        return

    sidecar = output_dir / _NOTIFIED_FILENAME
    state = _load_notified_state(sidecar)
    prior_keys = set(state.get("keys") or [])
    current_keys = {_intent_notify_key(i) for i in intents}
    new_intents = [i for i in intents if _intent_notify_key(i) not in prior_keys]

    if new_intents:
        placeable = [i for i in new_intents if i["allow_place"]]
        lines = [f"Mode: {payload['mode']}  |  {len(new_intents)} new of {len(intents)} queued"]
        for i in new_intents[:5]:
            notional = i["target_notional"] or 0.0
            flag = "  READY TO PLACE" if i["allow_place"] else ""
            lines.append(
                f"  {i['action']:<4} {i['symbol']:<6} ${notional:,.0f}  "
                f"conv={i['conviction']:.2f}{flag}"
            )
        if len(new_intents) > 5:
            lines.append(f"  … +{len(new_intents) - 5} more")
        title = "InvestYo — Trades Ready to Place" if placeable else "InvestYo — New Trade Proposals"
        priority = "high" if placeable else "default"
        try:
            notify(title, "\n".join(lines), priority=priority)
        except Exception as exc:
            logger.debug("queue_builder: notify() raised unexpectedly (%s)", exc)
        state["last_notified_at"] = payload.get("generated_at")
        state["last_notified_title"] = title
        state["last_notified_count"] = len(new_intents)
        state["last_notified_priority"] = priority

    state["keys"] = sorted(current_keys)
    _save_notified_state(sidecar, state)


def emit_execution_queue(
    run_result: Any,
    *,
    mode: Optional[str] = None,
    output_dir: Optional[Path] = None,
    config: Optional[Dict[str, Any]] = None,
    now: Optional[datetime] = None,
    macro_dto: Optional[Any] = None,
    side_effects: bool = True,
    commit_guard: Optional[Callable[[], ContextManager[bool]]] = None,
) -> Optional[Path]:
    """Build and atomically write `output/execution_queue.json`.

    Returns the written `Path`, or ``None`` when the execution mode is ``off``
    (the default) — in which case NOTHING is written and there is zero
    behavioural change.  Never raises: a write failure is logged and swallowed
    (CONSTRAINT #6) so a best-effort caller in the advisory loop is never
    destabilised by this bridge.  ``macro_dto`` is forwarded to
    ``build_execution_queue`` (see its docstring for the resolution order).

    ``side_effects=False`` writes the queue file but skips the ntfy push and
    its ``execution_queue_notified.json`` sidecar, and runs the risk gate
    without alerts or block-log writes (the daemon's shadow queue, step 5.2).

    ``commit_guard`` is the daemon's primary-mode run-ownership check (step
    5.3, ``pipeline.agentic_queue``). It is checked before the build (so a
    run that already lost ownership fires no risk-gate alert) and held around
    the final rename; when it yields False nothing is replaced, no push is
    sent, and ``None`` is returned. ``None`` (every other caller) changes
    nothing.
    """
    resolved_mode = _resolve_mode(mode)
    if resolved_mode == "off":
        return None

    if commit_guard is not None:
        try:
            with commit_guard() as _owns:
                still_owner = bool(_owns)
        except Exception as exc:  # pragma: no cover - defensive
            logger.warning("queue_builder: ownership check failed (%s); not emitting", exc)
            return None
        if not still_owner:
            logger.warning(
                "queue_builder: not emitting -- the writing run no longer owns the queue"
            )
            return None

    try:
        if side_effects:
            payload = build_execution_queue(
                run_result, mode=resolved_mode, config=config, now=now, macro_dto=macro_dto,
            )
        else:
            payload = build_execution_queue(
                run_result, mode=resolved_mode, config=config, now=now, macro_dto=macro_dto,
                side_effects=False,
            )
        if output_dir is None:
            from settings import settings
            output_dir = Path(settings.OUTPUT_DIR)
        output_dir = Path(output_dir)
        output_dir.mkdir(parents=True, exist_ok=True)
        path = output_dir / _QUEUE_FILENAME
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(payload, indent=2), encoding="utf-8")
        if commit_guard is None:
            tmp.replace(path)
        else:
            with commit_guard() as _allowed:
                if _allowed:
                    tmp.replace(path)
            if not _allowed:
                tmp.unlink(missing_ok=True)
                logger.warning(
                    "queue_builder: execution queue not written -- the writing run "
                    "lost ownership during the build"
                )
                return None
        logger.info(
            "Execution queue written (mode=%s, intents=%d, placeable=%d) → %s",
            resolved_mode, payload["n_intents"], payload["n_placeable"], path,
        )
    except Exception as exc:
        logger.warning("queue_builder: failed to emit execution queue (%s); skipping", exc)
        return None

    if not side_effects:
        return path

    try:
        _notify_new_intents(payload, output_dir)
    except Exception as exc:
        logger.debug("queue_builder: notify step failed (%s); queue file is unaffected", exc)

    return path
