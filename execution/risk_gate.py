"""
execution/risk_gate.py
======================
Synchronous pre-trade risk-check pipeline.  Every ``OrderIntent`` must pass
``PreTradeRiskGate.run_all()`` before it reaches the broker.

Design
------
* All checks are **synchronous** — callers pre-fetch broker snapshots async
  and inject them via ``RiskContext``.  This keeps the gate fast and
  unit-testable without async mocking.
* Unknown / missing context fields (``None``) cause the associated check to
  **pass conservatively** — a check never blocks due to absent data.
* ``max_order_rate_check`` is always run **last** so the rate counter is only
  incremented for orders that cleared all other checks.  Blocked orders never
  consume rate-limit budget.
* "Risk-increasing" (``_increases_risk``) is not "BUY": a SELL with
  ``allow_short`` (a forward-test sleeve opening a short) is judged like a new
  long, and a BUY that covers a short of the same strategy and symbol passes
  like a long's exit. Checks #0, 1, 2, 3, 4, 5, 6 and 9 judge only risk-increasing
  orders. For the long-only main_pipeline this is exactly "every BUY".
* Correlation is checked via **absolute value** — both highly-positive (herding
  risk) and highly-negative (tail P&L amplification) positions are blocked.

Checks (execution order)
------------------------
0.  kill_switch_halt        — soft halt (blocks risk-increasing orders) / hard halt (blocks all)
1.  max_position_size       — notional > MAX_POSITION_WEIGHT * account equity
                              (unpriced paper marks: see execution/unpriced_marks.py)
2.  portfolio_heat          — adverse open drawdown > MAX_PORTFOLIO_HEAT (6%)
3.  max_correlation         — |r| > MAX_CORRELATION (0.85) with any existing holding (risk-increasing only)
4.  daily_loss_limit        — intraday P&L < -DAILY_LOSS_LIMIT_PCT (2%)
5.  macro_kill_switch       — MacroEconomicDTO.killSwitch is True
6.  hmm_regime              — HMM risk-off prob > HMM_RISK_OFF_BLOCK_THRESHOLD (0.80)
7.  stress_scenario         — VIX > 30 AND premium-selling strategy
8.  market_hours            — outside NYSE RTH 09:30–16:00 ET
9.  minimum_validation      — risk-increasing order from a strategy whose validation is
                              deployable=False (RiskContext.validation_reports; exits always pass)
10. max_order_rate           — > MAX_ORDER_RATE_PER_MIN orders in 60 s
"""

from __future__ import annotations

import json
import logging
import math
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Iterable, Optional
from zoneinfo import ZoneInfo

import pandas as pd

from execution.broker_base import AccountSnapshot, OrderIntent, OrderSide, PositionSnapshot
from execution.kill_switch import GlobalKillSwitch
from execution.unpriced_marks import UnpricedExposure, exposure_block_reason, unpriced_exposure
from settings import settings

if TYPE_CHECKING:
    # Import only for type annotations to avoid circular dependency at runtime.
    from dto_models import MacroEconomicDTO

logger = logging.getLogger(__name__)

_ET = ZoneInfo("America/New_York")
_RTH_OPEN = (9, 30)    # 09:30 ET
_RTH_CLOSE = (16, 0)   # 16:00 ET


class HaltState(str, Enum):
    """Trading halt level read from the ``GlobalKillSwitch`` sentinel files."""
    NORMAL = "NORMAL"
    SOFT_HALT = "SOFT_HALT"
    HARD_HALT = "HARD_HALT"


@dataclass
class RiskCheckResult:
    """Result from a single pre-trade risk check."""
    check_name: str
    passed: bool
    reason: str


@dataclass
class RiskContext:
    """
    Per-call context supplied to ``PreTradeRiskGate.run_all()``.

    All fields are optional.  A ``None`` field causes the associated check
    to pass conservatively, EXCEPT ``start_of_day_equity`` (and ``account``
    for the daily loss check): a BUY with either missing is blocked by
    ``daily_loss_limit_check`` (fail closed, operator decision 2026-11);
    SELLs are unaffected.

    Unpriced marks (execution/unpriced_marks.py, 2026-11-30): positions the
    paper store valued at cost because no live quote was available
    (``PositionSnapshot.mark_is_estimated``; the ledger-wide total in
    ``AccountSnapshot.unpriced_value``) are written down to $0 by
    ``max_position_size``, ``portfolio_heat`` and ``daily_loss_limit`` while
    they are measurable, long and at most
    ``RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION`` of the account's equity;
    otherwise those checks block a risk-increasing order (fail closed, as
    before). Contexts with nothing unpriced are judged exactly as before.

    Parameters
    ----------
    macro : MacroEconomicDTO | None
        Current macro state (macro_kill_switch + hmm_regime + stress checks).
    open_positions : list[PositionSnapshot]
        Broker's current open-position snapshot (heat + correlation checks).
    account : AccountSnapshot | None
        Current account equity / cash (position-size + heat + loss-limit checks).
    returns_df : pd.DataFrame | None
        Daily-return history; columns = ticker symbols.  Used by correlation check.
    start_of_day_equity : float | None
        Account equity at the start of the ET session (daily loss-limit
        check; ``execution/start_of_day_equity.py`` saves it for the paper
        path). Missing / non-finite / <= 0 blocks a BUY.
    validation_reports : dict[str, bool]
        Maps strategy_id → deployable flag.  Missing key = pass (unless
        ``require_validation_report``).  Only BUYs are judged.  Production
        fills it only for ``main_pipeline``, only when
        ``settings.RISK_GATE_VALIDATION_OWNER_ENABLED`` (execution/validation_owner.py).
    is_premium_sell_strategy : bool
        When True, stress_scenario_check (VIX > 30) applies.
    current_prices : dict[str, float]
        Symbol → last price for position-size check.
    halt_state : HaltState | str | None
        Explicit halt-state override (tests / callers that already read the
        kill switch). ``None`` reads the ``GlobalKillSwitch`` sentinel files.
    halt_reason : str | None
        Reason string for an explicit ``halt_state``.
    timestamp : datetime | None
        Override wall-clock time (UTC or naïve-UTC) for deterministic tests of
        market_hours_check and max_order_rate_check.
    """
    macro: Optional["MacroEconomicDTO"] = None
    open_positions: list[PositionSnapshot] = field(default_factory=list)
    account: Optional[AccountSnapshot] = None
    returns_df: Optional[pd.DataFrame] = None
    start_of_day_equity: Optional[float] = None
    validation_reports: dict[str, bool] = field(default_factory=dict)
    is_premium_sell_strategy: bool = False
    current_prices: dict[str, float] = field(default_factory=dict)
    halt_state: Optional[HaltState | str] = None
    halt_reason: Optional[str] = None
    timestamp: Optional[datetime] = None
    #: ``"pre"`` / ``"post"`` only on paper extended-hours paths.
    #: ``market_hours_check`` then passes iff the intent's ``session`` is the
    #: same, ``PAPER_TRADING`` is on, and
    #: the wall clock (``shared.market_hours.paper_session`` with the offline,
    #: no-network regular-session reading) is in that session; otherwise the
    #: regular-hours rule applies. ``None`` (every other
    #: caller, incl. the Robinhood queue) = regular-hours rule, unchanged.
    paper_session: Optional[str] = None


# check method -> the ``check_name`` it reports (the name ``run_all(skip=...)``
# takes). Insertion order IS the run order of ``run_all``: kill-switch halt
# first, order rate always last.
_CHECK_NAME_BY_METHOD = {
    "kill_switch_halt_check": "kill_switch_halt",
    "max_position_size_check": "max_position_size",
    "portfolio_heat_check": "portfolio_heat",
    "max_correlation_check": "max_correlation",
    "daily_loss_limit_check": "daily_loss_limit",
    "macro_kill_switch_check": "macro_kill_switch",
    "hmm_regime_check": "hmm_regime",
    "stress_scenario_check": "stress_scenario",
    "market_hours_check": "market_hours",
    "minimum_validation_check": "minimum_validation",
    "max_order_rate_check": "max_order_rate",
}
_ALL_CHECK_NAMES = frozenset(_CHECK_NAME_BY_METHOD.values())
# Public alias: callers that hold a skip list (OrderManager(risk_skip=...))
# validate their names against it up front.
ALL_CHECK_NAMES = _ALL_CHECK_NAMES


#: Quantity tolerance when comparing a buy-to-cover with the short it closes.
_QTY_TOL = 1e-9


def _is_finite_number(value: object) -> bool:
    """True for a real, finite number. NaN/inf/None/non-numbers are not.

    Every comparison with NaN is False, so a NaN equity, price or quantity
    used to slip past the ``<= 0`` guards below and then pass
    ``notional > max_notional`` (docs/known_issues/
    risk_gate_nonfinite_inputs_pass_2026_11.md). The checks that use this
    fail closed for risk-increasing orders instead.
    """
    if value is None or isinstance(value, bool):
        return False
    try:
        return math.isfinite(float(value))
    except (TypeError, ValueError):
        return False


def _increases_risk(intent: OrderIntent, context: RiskContext) -> bool:
    """Whether ``intent`` adds exposure, the question every "don't add risk"
    check asks (soft halt, position size, heat, correlation, daily loss, macro
    kill switch, HMM, minimum validation).

    * A SELL with ``allow_short`` opens or grows a short: True.
    * Any other SELL closes or trims a long: False (as before).
    * A BUY is False only when it reduces an existing SHORT of the same
      ``strategy_id`` and symbol in ``context.open_positions`` and is no
      larger than it (a pure buy-to-cover). A BUY with no such short, or one
      larger than it (a flip into a long), is True.

    The long-only main_pipeline therefore sees exactly the old rule (every
    BUY judged, every SELL passes). An unreadable position row is ignored,
    which can only leave a BUY judged (fail closed).
    """
    if intent.side == OrderSide.SELL:
        return bool(getattr(intent, "allow_short", False))
    if intent.side != OrderSide.BUY:  # pragma: no cover - OrderSide has two members
        return True
    sym = str(intent.symbol).upper()
    short_qty = 0.0
    for p in context.open_positions or []:
        try:
            if p.strategy_id != intent.strategy_id or str(p.symbol).upper() != sym:
                continue
            q = float(p.qty)
        except Exception:  # noqa: BLE001 -- unreadable row: not evidence of a short
            continue
        if math.isfinite(q) and q < 0:
            short_qty += -q
    try:
        qty = float(intent.qty)
    except (TypeError, ValueError):
        return True
    if not (short_qty > 0 and math.isfinite(qty) and qty > 0):
        return True
    return qty > short_qty + _QTY_TOL

#: Checks that judge a specific ACCOUNT's state (size vs equity, open-position
#: heat, correlation with holdings, intraday P&L) rather than the market or the
#: system. The Robinhood queue skips these; see ``run_all``.
ACCOUNT_LEVEL_CHECKS = frozenset({
    "max_position_size", "portfolio_heat", "max_correlation", "daily_loss_limit",
})


def _wall_clock_utc() -> datetime:
    """The real current UTC time (tests patch this)."""
    return datetime.now(timezone.utc)


class PreTradeRiskGate:
    """
    Eleven-check pre-trade risk pipeline (Check #0 kill-switch halt + Checks #1-10).

    Thresholds default to ``settings.*`` counterparts and can be overridden
    per-instance for unit tests without monkey-patching global settings.
    """

    def __init__(
        self,
        *,
        max_position_size_pct: Optional[float] = None,
        max_portfolio_heat: Optional[float] = None,
        max_correlation: Optional[float] = None,
        daily_loss_limit_pct: Optional[float] = None,
        max_order_rate_per_min: Optional[int] = None,
        hmm_risk_off_block_threshold: Optional[float] = None,
        enforce_market_hours: Optional[bool] = None,
        require_validation_report: bool = False,
        side_effects: bool = True,
        redact_reasons: bool = False,
        max_unpriced_equity_fraction: Optional[float] = None,
    ) -> None:
        self.max_position_size_pct = (
            max_position_size_pct
            if max_position_size_pct is not None
            else settings.MAX_POSITION_WEIGHT
        )
        self.max_portfolio_heat = (
            max_portfolio_heat if max_portfolio_heat is not None else settings.MAX_PORTFOLIO_HEAT
        )
        self.max_correlation = (
            max_correlation if max_correlation is not None else settings.MAX_CORRELATION
        )
        self.daily_loss_limit_pct = (
            daily_loss_limit_pct
            if daily_loss_limit_pct is not None
            else settings.DAILY_LOSS_LIMIT_PCT
        )
        self.max_order_rate_per_min = (
            max_order_rate_per_min
            if max_order_rate_per_min is not None
            else settings.MAX_ORDER_RATE_PER_MIN
        )
        self.hmm_risk_off_block_threshold = (
            hmm_risk_off_block_threshold
            if hmm_risk_off_block_threshold is not None
            else settings.HMM_RISK_OFF_BLOCK_THRESHOLD
        )
        self.enforce_market_hours = (
            enforce_market_hours
            if enforce_market_hours is not None
            else settings.RISK_GATE_ENFORCE_MARKET_HOURS
        )
        # Largest unpriced share of a ledger's equity that is written down to
        # $0 instead of blocking (execution/unpriced_marks.py).
        self.max_unpriced_equity_fraction = (
            max_unpriced_equity_fraction
            if max_unpriced_equity_fraction is not None
            else getattr(settings, "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", 0.0)
        )
        # When True, block a strategy that has no entry in validation_reports.
        # Default False: unknown strategy passes conservatively.
        self.require_validation_report = require_validation_report
        # False = a read-only "what would the gate say" run (the daemon's
        # shadow execution queue, step 5.2): the verdicts are identical, but
        # no alert is sent and nothing is appended to risk_gate_blocks.jsonl,
        # so a comparison run can't page the operator or inflate the block
        # count the dashboard shows. Default True keeps every existing
        # caller's behaviour.
        self.side_effects = bool(side_effects)
        # True = a blinded study's account (the agent paper test): ``run_all``
        # reports, logs and records only the NAME of a check, and the heat alert
        # is not sent, because the reason text states the account's equity, heat
        # or loss. The verdict is the same. Default False changes nothing.
        self.redact_reasons = bool(redact_reasons)

        # Rolling deque of UTC timestamps for rate-limit tracking.
        # Only populated when ALL prior checks pass — blocked orders never burn budget.
        self._order_timestamps: deque[datetime] = deque()

    # ------------------------------------------------------------------
    # Individual checks
    # ------------------------------------------------------------------

    def kill_switch_halt_check(
        self, intent: OrderIntent, context: RiskContext
    ) -> RiskCheckResult:
        """Check #0: kill-switch halt.

        Blocks risk-increasing orders (``_increases_risk``: a BUY, or a SELL
        that opens a short) under SOFT_HALT — risk-reducing exits, long SELLs
        and buy-to-covers, still pass — and blocks all orders under HARD_HALT.

        The state comes from ``context.halt_state`` when a caller supplies one,
        otherwise from the ``GlobalKillSwitch`` sentinel files. If reading the
        sentinels fails, the check fails SAFE to SOFT_HALT rather than letting
        the order through as if nothing were set.
        """
        name = "kill_switch_halt"
        state: Optional[HaltState] = None
        reason = ""

        if context.halt_state is not None:
            try:
                state = HaltState(context.halt_state)
            except ValueError:
                state = None
            reason = context.halt_reason or ""
        else:
            try:
                ks = GlobalKillSwitch()
                if ks.is_active():
                    state = HaltState.HARD_HALT
                    reason = ks.reason()
                elif ks.is_soft_halt_active():
                    state = HaltState.SOFT_HALT
                    reason = ks.soft_halt_reason()
            except Exception as exc:
                logger.error(
                    "risk_gate: kill_switch_halt_check could not read the kill-switch "
                    "sentinels (%s) — failing SAFE to SOFT_HALT rather than "
                    "silently passing the order through.",
                    exc, exc_info=True,
                )
                state = HaltState.SOFT_HALT
                reason = f"kill-switch halt evaluation failed: {exc}"

        if state == HaltState.HARD_HALT:
            msg = f"HARD_HALT active: {reason or 'kill switch engaged'} — all order submissions blocked"
            self._alert_halt("HARD_HALT", reason, intent.symbol)
            return RiskCheckResult(name, False, msg)

        if state == HaltState.SOFT_HALT:
            if _increases_risk(intent, context):
                msg = (
                    f"SOFT_HALT active: {reason or 'soft halt engaged'} — risk-increasing "
                    f"{intent.side.value.upper()} orders blocked"
                )
                self._alert_halt("SOFT_HALT", reason, intent.symbol)
                return RiskCheckResult(name, False, msg)
            return RiskCheckResult(
                name, True, f"SOFT_HALT active — risk-reducing {intent.side.value.upper()} allowed ({reason or 'soft halt'})"
            )

        return RiskCheckResult(name, True, "halt state: NORMAL")

    def _alert_halt(self, state_str: str, reason: str, symbol: str) -> None:
        """Dispatch an alert when a kill-switch halt blocks an order."""
        if not getattr(self, "side_effects", True):
            return
        try:
            from observability.alerts import send_alert
            send_alert(
                "WARNING" if state_str == "SOFT_HALT" else "CRITICAL",
                f"Kill-switch {state_str} blocked order for {symbol}. Reason: {reason}",
                extra={"type": "kill_switch_halt", "state": state_str, "reason": reason, "symbol": symbol},
                dedup_key="kill_switch_halt",
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("risk_gate: send_alert on kill_switch_halt failed (%s)", exc)

    def _unpriced_verdict(self, context: RiskContext) -> tuple[Optional[str], UnpricedExposure]:
        """``(block reason or None, exposure)`` for the context's unpriced marks.

        ``data/paper_account_store.py`` values a position with no live quote
        at its average cost (``mark_is_estimated=True``), so its unrealized
        P&L reads 0 and it puts an unmeasured amount into equity. The
        exposure unions the account's ledger-wide ``unpriced_value`` /
        ``unpriced_symbols`` with the context positions' flags
        (execution/unpriced_marks.py). A reason means a risk-increasing order
        is blocked (unmeasurable, short, equity not > 0, or over
        ``max_unpriced_equity_fraction``); None with ``exposure.any`` means
        the unpriced positions are written down to $0 instead. An unreadable
        position row counts as estimated and unmeasurable.
        """
        exp = unpriced_exposure(context.account, context.open_positions)
        limit = getattr(self, "max_unpriced_equity_fraction", None)
        if limit is None:  # an instance built without __init__ (test doubles)
            limit = getattr(settings, "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", 0.0)
        return exposure_block_reason(exp, limit), exp

    @staticmethod
    def _unpriced_note(exp: UnpricedExposure) -> str:
        return (
            f"sized against ${exp.priced_equity:,.0f} priced equity "
            f"(${exp.ledger_value:,.0f} unpriced: {', '.join(exp.symbols) or '(unnamed)'} "
            "valued at $0)"
        )

    def max_position_size_check(
        self, intent: OrderIntent, context: RiskContext
    ) -> RiskCheckResult:
        """Block BUY when notional > max_position_size_pct * account equity.

        Unpriced marks (``_unpriced_verdict``): the limit is
        ``max_position_size_pct x (E - U)``, the equity with every position
        that has no live quote valued at $0. The check fails closed for a
        risk-increasing order when that exposure is unmeasurable, short, on a
        non-positive equity or above ``max_unpriced_equity_fraction``.

        **Missing vs NaN price (deliberate asymmetry).** A symbol with no entry
        in ``context.current_prices`` PASSES ("no market price -- skipping"); a
        NaN entry FAILS CLOSED for a risk-increasing BUY. A builder whose price
        lookup failed must therefore record NaN, never leave the symbol out. The
        one builder that leaves BUYs unpriced on purpose is the Robinhood queue
        (``execution/queue_builder.py``): those intents are notional-sized and
        capped, and the share count comes later from a live quote. The operator
        decided on 2026-11-25 to keep this check unchanged. Every builder is
        pinned by ``tests/test_risk_gate_missing_price_invariant.py``
        (docs/known_issues/risk_gate_missing_price_asymmetry_2026_11.md).
        """
        name = "max_position_size"
        if not _increases_risk(intent, context):
            return RiskCheckResult(name, True, f"risk-reducing {intent.side.value.upper()} — position-size check skipped")
        block, unpriced = self._unpriced_verdict(context)
        if block is not None:
            return RiskCheckResult(name, False, block)
        if unpriced.any:
            # Measured, long and within the limit: size against E - U (> 0,
            # checked by the verdict) BEFORE the "equity <= 0 -> skip" branch.
            equity = unpriced.priced_equity
        else:
            if context.account is None:
                return RiskCheckResult(name, True, "no account snapshot — skipping")
            equity = context.account.equity
            if not _is_finite_number(equity):
                return RiskCheckResult(
                    name, False,
                    f"account equity is not a finite number ({equity!r}) — position size "
                    "unmeasured; failing closed for BUY",
                )
            if equity <= 0:
                return RiskCheckResult(name, True, "no account snapshot — skipping")
        price = context.current_prices.get(intent.symbol.upper())
        if price is None:
            return RiskCheckResult(name, True, "no market price — skipping")
        if not _is_finite_number(price):
            return RiskCheckResult(
                name, False,
                f"{intent.symbol} market price is not a finite number ({price!r}) — "
                "failing closed for BUY",
            )
        if price <= 0:
            return RiskCheckResult(name, True, "no market price — skipping")
        if not _is_finite_number(intent.qty):
            return RiskCheckResult(
                name, False,
                f"{intent.symbol} order quantity is not a finite number ({intent.qty!r}) — "
                "failing closed for BUY",
            )
        notional = intent.qty * price
        max_notional = self.max_position_size_pct * equity
        if not (_is_finite_number(notional) and _is_finite_number(max_notional)):
            return RiskCheckResult(
                name, False,
                f"{intent.symbol} notional ({notional!r}) or limit ({max_notional!r}) is not "
                "a finite number — failing closed for BUY",
            )
        if notional > max_notional:
            if unpriced.any:
                return RiskCheckResult(
                    name, False,
                    f"{intent.symbol} notional ${notional:,.0f} > max ${max_notional:,.0f} "
                    f"({self.max_position_size_pct*100:.0f}% of ${equity:,.0f} equity after valuing "
                    f"${unpriced.ledger_value:,.0f} unpriced ({', '.join(unpriced.symbols)}) at $0)",
                )
            return RiskCheckResult(
                name, False,
                f"{intent.symbol} notional ${notional:,.0f} > max ${max_notional:,.0f} "
                f"({self.max_position_size_pct*100:.0f}% of ${context.account.equity:,.0f} equity)",
            )
        if unpriced.any:
            return RiskCheckResult(
                name, True,
                f"notional ${notional:,.0f} ≤ ${max_notional:,.0f}; {self._unpriced_note(unpriced)}",
            )
        return RiskCheckResult(name, True, f"notional ${notional:,.0f} ≤ ${max_notional:,.0f}")

    def portfolio_heat_check(
        self, intent: OrderIntent, context: RiskContext
    ) -> RiskCheckResult:
        """Block new BUY when aggregate adverse open P&L > MAX_PORTFOLIO_HEAT.

        Unpriced marks (``_unpriced_verdict``): a context position with no
        live quote has an unrealized P&L that reads 0, which is not a measured
        "no loss", so it counts as a total loss -- its cost
        (``exposure.context_value``) is added to the measured adverse P&L of
        the priced positions -- and heat is taken against ``E - U`` (the
        ledger's equity with every unpriced position at $0). Fails closed for
        a risk-increasing order when that exposure is unmeasurable, short, on
        a non-positive equity or above ``max_unpriced_equity_fraction``.
        """
        name = "portfolio_heat"
        if not _increases_risk(intent, context):
            return RiskCheckResult(name, True, f"risk-reducing {intent.side.value.upper()} — heat check skipped")
        if not context.open_positions:
            return RiskCheckResult(name, True, "no open positions — heat = 0%")
        block, unpriced = self._unpriced_verdict(context)
        if block is not None:
            return RiskCheckResult(name, False, block)
        if unpriced.any:
            equity = unpriced.priced_equity  # E - U > 0, checked by the verdict
            priced = [
                p for p in context.open_positions if not bool(getattr(p, "mark_is_estimated", False))
            ]
        else:
            if context.account is None:
                return RiskCheckResult(name, True, "no account snapshot — skipping")
            equity = context.account.equity
            if not _is_finite_number(equity):
                return RiskCheckResult(
                    name, False,
                    f"account equity is not a finite number ({equity!r}) — heat unmeasured; "
                    "failing closed for BUY",
                )
            if equity <= 0:
                return RiskCheckResult(name, True, "no account snapshot — skipping")
            priced = list(context.open_positions)
        # A NaN unrealized P&L fails `< 0` and would silently drop out of the
        # sum below, under-counting heat: unmeasured, so fail closed.
        unmeasured_pl = sorted(
            p.symbol for p in priced if not _is_finite_number(p.unrealized_pl)
        )
        if unmeasured_pl:
            return RiskCheckResult(
                name, False,
                "open position(s) " + ", ".join(unmeasured_pl) + " have a non-finite "
                "unrealized P&L — heat unmeasured; failing closed for BUY",
            )
        if not _is_finite_number(self.max_portfolio_heat):
            return RiskCheckResult(
                name, False,
                f"heat limit is not a finite number ({self.max_portfolio_heat!r}) — "
                "failing closed for BUY",
            )
        adverse_pl = sum(
            abs(p.unrealized_pl) for p in priced if p.unrealized_pl < 0
        )
        if unpriced.any:
            adverse_pl += unpriced.context_value  # worst case: worthless
        heat = adverse_pl / equity
        note = ""
        if unpriced.any:
            note = (
                f" (${unpriced.context_value:,.0f} unpriced cost counted as lost, against "
                f"${equity:,.0f} equity after valuing ${unpriced.ledger_value:,.0f} unpriced "
                f"({', '.join(unpriced.symbols)}) at $0)"
            )
        if heat > self.max_portfolio_heat:
            reason = (
                f"portfolio heat {heat*100:.2f}% > limit {self.max_portfolio_heat*100:.2f}% — "
                "halting new long exposure" + note
            )
            self._alert_portfolio_heat(heat, intent.symbol)
            return RiskCheckResult(name, False, reason)
        return RiskCheckResult(name, True, f"heat {heat*100:.2f}% ≤ {self.max_portfolio_heat*100:.2f}%" + note)

    def _alert_portfolio_heat(self, heat: float, symbol: str) -> None:
        """Dispatch a WARNING alert when the portfolio-heat check blocks an order.

        Only called from the failing branch of ``portfolio_heat_check`` — a
        passing check is expected steady-state, not something an operator
        needs paged about (that would itself be an alert-storm source).
        ``dedup_key`` is intentionally NOT per-symbol: portfolio heat is a
        single aggregate account-level condition (unlike per-symbol
        correlation), so repeated blocks across different incoming symbols
        while heat stays elevated should still collapse to one alert.
        Lazy-imported and guarded per this codebase's dead-letter convention
        (CONSTRAINT #6) — a broken alert channel must never affect the
        already-computed risk-gate verdict.
        """
        if not getattr(self, "side_effects", True) or getattr(self, "redact_reasons", False):
            return
        try:
            from observability.alerts import send_alert
            send_alert(
                "WARNING",
                f"Portfolio heat {heat*100:.2f}% exceeds limit {self.max_portfolio_heat*100:.2f}% "
                f"— new BUY for {symbol} blocked by pre-trade risk gate.",
                extra={"type": "portfolio_heat", "heat": heat, "symbol": symbol},
                dedup_key="portfolio_heat",
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("risk_gate: send_alert on portfolio_heat failed (%s)", exc)

    def max_correlation_check(
        self, intent: OrderIntent, context: RiskContext
    ) -> RiskCheckResult:
        """Block when |r| > MAX_CORRELATION between new symbol and any existing position.

        Only risk-increasing orders (``_increases_risk``) are judged: closing or
        trimming a long (or covering a short) reduces the correlated exposure
        this check caps, so blocking it -- on a high |r| or a NaN correlation --
        would trap the account in the very concentration it guards against.
        """
        name = "max_correlation"
        if not _increases_risk(intent, context):
            return RiskCheckResult(name, True, "risk-reducing order — correlation check skipped")
        if context.returns_df is None or context.returns_df.empty:
            return RiskCheckResult(name, True, "no returns data — skipping")
        new_sym = intent.symbol.upper()
        existing = [p.symbol.upper() for p in context.open_positions]
        if not existing:
            return RiskCheckResult(name, True, "no existing positions — not applicable")
        if new_sym not in context.returns_df.columns:
            return RiskCheckResult(name, True, f"{new_sym} not in returns_df — skipping")
        new_ret = context.returns_df[new_sym].dropna()
        if len(new_ret) < 20:
            return RiskCheckResult(name, True, f"{new_sym} has < 20 observations — skipping")
        for sym in existing:
            if sym == new_sym:
                # A new order for a symbol we already hold is self-correlated
                # by definition (r=1.0 against itself) -- comparing it to its
                # own return series would always self-block. Only compare
                # against genuinely DIFFERENT existing holdings.
                continue
            if sym not in context.returns_df.columns:
                continue
            other_ret = context.returns_df[sym].dropna()
            common = new_ret.index.intersection(other_ret.index)
            if len(common) < 20:
                continue
            corr = float(new_ret.loc[common].corr(other_ret.loc[common]))
            if pd.isna(corr):
                # A degenerate/near-constant return series (std ~= 0) makes
                # corr() return NaN. abs(NaN) > threshold silently evaluates
                # False, letting a data-quality problem pass as "safe" --
                # fail closed instead (CLAUDE.md's degenerate-std guard
                # convention: never let NaN silently take the passing branch).
                reason = (
                    f"{new_sym} ↔ {sym}: correlation is NaN (degenerate/near-constant "
                    "return series) — failing closed, data quality issue"
                )
                self._alert_correlation_concentration(new_sym, sym, float("nan"))
                return RiskCheckResult(name, False, reason)
            if abs(corr) > self.max_correlation:
                reason = (
                    f"{new_sym} ↔ {sym}: |r|={abs(corr):.3f} > threshold {self.max_correlation:.2f}"
                )
                self._alert_correlation_concentration(new_sym, sym, corr)
                return RiskCheckResult(name, False, reason)
        return RiskCheckResult(name, True, f"all pairwise |r| ≤ {self.max_correlation:.2f}")

    def _alert_correlation_concentration(self, new_sym: str, existing_sym: str, corr: float) -> None:
        """Dispatch a WARNING alert when the correlation check blocks an order.

        Only called from the failing branch — a passing check is expected
        steady-state and would create an alert storm if it also alerted.
        ``dedup_key="correlation_concentration"`` is a single shared bucket
        (not per-symbol-pair) since a concentrated portfolio tends to trip
        this check across many candidate symbols simultaneously; alerting on
        each pair individually would itself be the alert-storm this dedup
        layer exists to prevent. Lazy-imported and guarded (CONSTRAINT #6) —
        a broken alert channel must never affect the already-computed
        risk-gate verdict.
        """
        if not getattr(self, "side_effects", True):
            return
        try:
            from observability.alerts import send_alert
            send_alert(
                "WARNING",
                f"Single-name correlation concentration: {new_sym} ↔ {existing_sym} "
                f"|r|={abs(corr):.3f} > threshold {self.max_correlation:.2f} — "
                f"order for {new_sym} blocked by pre-trade risk gate.",
                extra={
                    "type": "correlation_concentration",
                    "new_symbol": new_sym,
                    "existing_symbol": existing_sym,
                    "correlation": corr,
                },
                dedup_key="correlation_concentration",
            )
        except Exception as exc:  # pragma: no cover - defensive
            logger.debug("risk_gate: send_alert on max_correlation failed (%s)", exc)

    def daily_loss_limit_check(
        self, intent: OrderIntent, context: RiskContext
    ) -> RiskCheckResult:
        """Block BUY when today's P&L < -DAILY_LOSS_LIMIT_PCT of start-of-day equity.

        Fails closed for a BUY (operator decision, 2026-11): a missing,
        non-finite or non-positive start-of-day equity, or a missing /
        non-finite current equity, blocks it -- the limit cannot be measured,
        and it used to pass silently. SELLs always pass.

        Unpriced marks (``_unpriced_verdict``): current equity is ``E - U``
        (every position with no live quote at $0), so their value counts as
        lost today; blocked when that exposure is unmeasurable, short, on a
        non-positive equity or above ``max_unpriced_equity_fraction``. The
        start-of-day value callers pass comes from
        ``execution/start_of_day_equity.py::for_risk_gate``, which adds back
        the above-cost gain of a name that was unpriced when it was recorded
        and is priced now (so that gain never hides a loss).
        """
        name = "daily_loss_limit"
        if not _increases_risk(intent, context):
            return RiskCheckResult(name, True, f"risk-reducing {intent.side.value.upper()} — loss limit skipped")
        sod = context.start_of_day_equity
        try:
            sod_ok = sod is not None and math.isfinite(float(sod)) and float(sod) > 0
        except (TypeError, ValueError):
            sod_ok = False
        if not sod_ok:
            return RiskCheckResult(
                name, False,
                f"start-of-day equity unavailable ({sod!r}) — daily loss limit unmeasured; "
                "failing closed for BUY",
            )
        current = getattr(context.account, "equity", None) if context.account is not None else None
        try:
            current_ok = current is not None and math.isfinite(float(current))
        except (TypeError, ValueError):
            current_ok = False
        if not current_ok:
            return RiskCheckResult(
                name, False,
                "current account equity unavailable — daily loss limit unmeasured; "
                "failing closed for BUY",
            )
        block, unpriced = self._unpriced_verdict(context)
        if block is not None:
            return RiskCheckResult(name, False, block)
        note = ""
        if unpriced.any:
            current = unpriced.priced_equity
            note = (
                f" (current equity ${current:,.0f} after valuing ${unpriced.ledger_value:,.0f} "
                f"unpriced ({', '.join(unpriced.symbols)}) at $0)"
            )
        pnl_pct = (float(current) - float(sod)) / float(sod)
        if pnl_pct < -self.daily_loss_limit_pct:
            return RiskCheckResult(
                name, False,
                f"intraday P&L {pnl_pct*100:.2f}% < limit -{self.daily_loss_limit_pct*100:.2f}% — "
                "halting new orders" + note,
            )
        return RiskCheckResult(
            name, True, f"intraday P&L {pnl_pct*100:.2f}% ≥ -{self.daily_loss_limit_pct*100:.2f}%" + note
        )

    def macro_kill_switch_check(
        self, intent: OrderIntent, context: RiskContext
    ) -> RiskCheckResult:
        """Block all new BUY orders when MacroEconomicDTO.killSwitch is True.

        The regime veto is skipped when ``settings.MACRO_REGIME_GATE_ENABLED``
        is ``False`` — the operator has selected hybrid mode (technical signals
        run without macro veto).  The GUI Observability tab controls this flag
        and displays a persistent warning when it is off. Missing macro data
        (``data_unavailable``) is not a regime reading and still blocks with the
        flag off (CONSTRAINT #6, as ``strategy_engine._kill_switch_forces_hold``
        does): the paper sleeves rely on this check to refuse such buys.
        """
        name = "macro_kill_switch"
        # Operator override: gate disabled → no regime veto (hybrid mode).
        if not settings.MACRO_REGIME_GATE_ENABLED:
            if (getattr(context.macro, "data_unavailable", False) is True
                    and _increases_risk(intent, context)):
                # Same reason form as below: execution/gate_digest.py parses it.
                return RiskCheckResult(
                    name, False,
                    "macro kill switch active (macro data unavailable, failing closed; "
                    f"regime={context.macro.market_regime})",
                )
            return RiskCheckResult(
                name, True,
                "macro regime gate disabled by operator (MACRO_REGIME_GATE_ENABLED=false)"
            )
        if context.macro is None:
            return RiskCheckResult(name, True, "no macro context — skipping")
        if not _increases_risk(intent, context):
            return RiskCheckResult(name, True, f"risk-reducing {intent.side.value.upper()} — macro kill switch skipped")
        if context.macro.killSwitch:
            if getattr(context.macro, "data_unavailable", False) is True:
                # Wording only (the verdict is the DTO's, unchanged): the
                # DTO's VIX/Sahm are substituted placeholders when the macro
                # inputs were missing, so they are not reported as readings
                # (CONSTRAINT #4). execution/gate_digest.py parses this form.
                return RiskCheckResult(
                    name, False,
                    "macro kill switch active (macro data unavailable, failing closed; "
                    f"regime={context.macro.market_regime})",
                )
            sahm = getattr(context.macro, "sahm_rule_indicator", None)
            sahm_str = f", sahm={sahm:.2f}" if isinstance(sahm, (int, float)) else ""
            # "; inputs measured" only when the DTO affirmatively says its
            # inputs were real (data_unavailable is False); a macro object
            # without the attribute gets no marker, so a reader cannot tell.
            measured = "; inputs measured" if getattr(context.macro, "data_unavailable", None) is False else ""
            return RiskCheckResult(
                name, False,
                f"macro kill switch active (regime={context.macro.market_regime}, "
                f"vix={context.macro.vix:.1f}{sahm_str}{measured})",
            )
        return RiskCheckResult(
            name, True, f"macro kill switch inactive (regime={context.macro.market_regime})"
        )

    def hmm_regime_check(
        self, intent: OrderIntent, context: RiskContext
    ) -> RiskCheckResult:
        """Block new longs when HMM risk-off probability > HMM_RISK_OFF_BLOCK_THRESHOLD."""
        name = "hmm_regime"
        if context.macro is None or context.macro.hmm_risk_on_probability is None:
            return RiskCheckResult(name, True, "HMM probability unavailable — skipping")
        if not _is_finite_number(context.macro.hmm_risk_on_probability):
            # Unmeasured is treated like missing (operator, 2026-11-25): skip,
            # with an honest reason instead of "risk-off=nan <= threshold".
            return RiskCheckResult(
                name, True,
                f"HMM probability unmeasured ({context.macro.hmm_risk_on_probability!r}) — skipping",
            )
        if not _increases_risk(intent, context):
            return RiskCheckResult(name, True, f"risk-reducing {intent.side.value.upper()} — HMM check skipped")
        risk_off = 1.0 - context.macro.hmm_risk_on_probability
        threshold_attr = getattr(context.macro, "hmm_risk_off_block_threshold", self.hmm_risk_off_block_threshold)
        try:
            threshold = float(threshold_attr)
        except (TypeError, ValueError):
            threshold = float(self.hmm_risk_off_block_threshold)

        if risk_off > threshold:
            # Bear-regime size-down (operator, 2026-11-23): in "size_down"
            # mode a high risk-off reading no longer vetoes the order; the
            # regime sizing multiplier (signals/regime_multiplier.py::
            # bear_sizing_multiplier, floored at HMM_BEAR_MIN_SIZE_MULTIPLIER)
            # already made it smaller. The check stays in the result list
            # so the audit trail shows the reading. "block" mode is unchanged.
            if getattr(settings, "HMM_REGIME_GATE_MODE", "block") == "size_down":
                floor = getattr(settings, "HMM_BEAR_MIN_SIZE_MULTIPLIER", float("nan"))
                try:
                    floor_txt = f"{float(floor):.2f}"
                except (TypeError, ValueError):
                    floor_txt = "unset"
                return RiskCheckResult(
                    name, True,
                    f"size-down mode: HMM risk-off={risk_off:.3f} > {threshold:.2f} — "
                    f"sized by regime multiplier (floor {floor_txt})",
                )
            return RiskCheckResult(
                name, False,
                f"HMM risk-off={risk_off:.3f} > block threshold {threshold:.2f}",
            )
        return RiskCheckResult(
            name, True, f"HMM risk-off={risk_off:.3f} ≤ {threshold:.2f}"
        )

    def stress_scenario_check(
        self, intent: OrderIntent, context: RiskContext
    ) -> RiskCheckResult:
        """Block premium-selling orders during elevated-vol regimes (VIX > 30).

        Reads context.macro.vix directly and therefore does NOT go through
        MacroEconomicDTO.killSwitch -- so it also independently checks
        context.macro.data_unavailable (CONSTRAINT #4/#6): when the macro
        snapshot behind the DTO was missing critical FRED series this cycle,
        the raw VIX reading is a substituted benign default, not a real
        measurement, and must not be trusted to wave through the highest
        tail-risk strategy class (premium selling). getattr with a False
        default keeps this safe against a context.macro built by older test
        code without the attribute.
        """
        name = "stress_scenario"
        if not context.is_premium_sell_strategy:
            return RiskCheckResult(name, True, "not a premium-sell strategy — skipped")
        if context.macro is None:
            return RiskCheckResult(name, True, "no macro context — skipping")
        if getattr(context.macro, "data_unavailable", False):
            return RiskCheckResult(
                name, False,
                "macro data unavailable — blocking premium-sell orders (fail closed)",
            )
        if context.macro.vix > 30.0:
            return RiskCheckResult(
                name, False,
                f"VIX={context.macro.vix:.1f} > 30 — blocking premium-sell orders",
            )
        return RiskCheckResult(name, True, f"VIX={context.macro.vix:.1f} ≤ 30")

    def market_hours_check(
        self, intent: OrderIntent, context: RiskContext
    ) -> RiskCheckResult:
        """Block orders outside NYSE regular trading hours (09:30–16:00 ET)."""
        name = "market_hours"
        if not self.enforce_market_hours:
            return RiskCheckResult(name, True, "market-hours enforcement disabled")
        now_utc = context.timestamp or datetime.now(timezone.utc)
        if now_utc.tzinfo is None:
            now_utc = now_utc.replace(tzinfo=timezone.utc)
        now_et = now_utc.astimezone(_ET)
        ext = getattr(context, "paper_session", None)
        if (
            ext in ("pre", "post")
            and getattr(intent, "session", None) == ext
            and bool(getattr(settings, "PAPER_TRADING", False))
        ):
            # Paper extended hours: the WALL clock (never context.timestamp, a
            # cycle-start time) must be in that session. Anything else --
            # mismatch, closed, clock failure -- falls through to the RTH rule
            # below, which blocks pre-/post-market (fail closed). The gate runs
            # synchronously inside OrderManager's async submit, so it uses the
            # OFFLINE regular-session reading (weekday clock + NYSE holiday
            # calendar, no network) and never is_us_market_open_now's FMP
            # read. The broker re-checks with the FMP-backed reading off the
            # event loop before it fills.
            wall_utc = _wall_clock_utc()
            try:
                from shared.market_hours import (
                    offline_us_market_open as _offline_open,
                    paper_session as _paper_session,
                )

                actual = _paper_session(wall_utc, regular_open=_offline_open(wall_utc))
            except Exception as exc:  # noqa: BLE001 - fail closed via the RTH rule
                logger.warning("market_hours_check: paper session clock unavailable: %s", exc)
                actual = None
            if actual == ext:
                wall_et = wall_utc.astimezone(_ET)
                return RiskCheckResult(
                    name, True,
                    f"paper extended session {ext}: {wall_et.strftime('%H:%M')} ET",
                )
        open_t = now_et.replace(hour=_RTH_OPEN[0], minute=_RTH_OPEN[1], second=0, microsecond=0)
        close_t = now_et.replace(hour=_RTH_CLOSE[0], minute=_RTH_CLOSE[1], second=0, microsecond=0)
        if not (open_t <= now_et <= close_t):
            return RiskCheckResult(
                name, False,
                f"market closed: {now_et.strftime('%H:%M')} ET is outside RTH (09:30–16:00 ET)",
            )
        return RiskCheckResult(name, True, f"market open: {now_et.strftime('%H:%M')} ET")

    def minimum_validation_check(
        self, intent: OrderIntent, context: RiskContext
    ) -> RiskCheckResult:
        """Block new entries from strategies whose validation marks deployable=False.

        Exits (anything that is not a BUY) always pass: a failed or stale
        validation is a reason to stop adding risk, never to stay trapped in
        a position (signal exits, ATR stops and RISK REDUCE must still run).
        """
        name = "minimum_validation"
        sid = intent.strategy_id
        if not _increases_risk(intent, context):
            return RiskCheckResult(name, True, f"risk-reducing {intent.side.value.upper()} — exits are never blocked by validation")
        if sid not in context.validation_reports:
            if self.require_validation_report:
                return RiskCheckResult(
                    name, False,
                    f"strategy '{sid}' has no validation report — blocked (require_validation_report=True)",
                )
            return RiskCheckResult(name, True, f"strategy '{sid}' not in registry — pass conservatively")
        if not context.validation_reports[sid]:
            return RiskCheckResult(name, False, f"strategy '{sid}' is deployable=False — blocked")
        return RiskCheckResult(name, True, f"strategy '{sid}' is deployable")

    def max_order_rate_check(
        self, intent: OrderIntent, context: RiskContext
    ) -> RiskCheckResult:
        """Block when ≥ MAX_ORDER_RATE_PER_MIN orders submitted in the last 60 s.

        MUST be the last check — timestamp is only recorded after all prior checks
        pass.  Blocked orders do not consume rate-limit budget.
        """
        name = "max_order_rate"
        now = context.timestamp or datetime.now(timezone.utc)
        if now.tzinfo is None:
            now = now.replace(tzinfo=timezone.utc)
        cutoff = now - timedelta(seconds=60)
        while self._order_timestamps and self._order_timestamps[0] < cutoff:
            self._order_timestamps.popleft()
        count = len(self._order_timestamps)
        if count >= self.max_order_rate_per_min:
            return RiskCheckResult(
                name, False,
                f"{count} orders in past 60 s ≥ limit {self.max_order_rate_per_min}",
            )
        self._order_timestamps.append(now)
        return RiskCheckResult(name, True, f"{count + 1}/{self.max_order_rate_per_min} in past 60 s")

    # ------------------------------------------------------------------
    # Aggregate runner
    # ------------------------------------------------------------------

    def run_all(
        self,
        intent: OrderIntent,
        context: RiskContext,
        *,
        skip: Iterable[str] = (),
    ) -> tuple[bool, list[RiskCheckResult]]:
        """
        Run all checks in sequence; short-circuit at the first failure.

        ``skip`` names checks (their ``check_name``) that are NOT run at all.
        The default ``()`` runs every check, exactly as before. The Robinhood
        queue builder passes :data:`ACCOUNT_LEVEL_CHECKS`: its context comes
        from the daemon's main-account snapshot, while the queue is executed
        in the separate Agentic account, so account-level checks there would
        judge the wrong account. The Agentic preflight
        (``execution/agentic_preflight.py``) owns them against the live
        Agentic account instead.

        Returns
        -------
        (all_passed, results)
            ``all_passed`` is True only when every check returned passed=True.
            ``results`` contains checks evaluated up to and including the first failure.
        """
        skipped = frozenset(skip)
        unknown = skipped - _ALL_CHECK_NAMES
        if unknown:
            # A typo here would silently re-enable a check the caller meant to
            # defer (or vice versa), so refuse it loudly.
            raise ValueError(f"run_all: unknown check name(s) in skip: {sorted(unknown)}")
        # Order matters: kill switch first, order rate always last. Looked up
        # by attribute name so a test that patches one check still works.
        checks = [
            getattr(self, method)
            for method, check_name in _CHECK_NAME_BY_METHOD.items()
            if check_name not in skipped
        ]
        results: list[RiskCheckResult] = []
        for fn in checks:
            result = fn(intent, context)
            if getattr(self, "redact_reasons", False):
                result = RiskCheckResult(result.check_name, result.passed, result.check_name)
            results.append(result)
            if not result.passed:
                logger.warning(
                    "PRE-TRADE GATE BLOCKED [%s]: %s | %s %s x %.4f",
                    result.check_name,
                    result.reason,
                    intent.side.value.upper(),
                    intent.symbol,
                    intent.qty,
                )
                self._append_block_log(result, intent, context)
                return False, results
        logger.debug(
            "Pre-trade gate PASSED for %s %s x %.4f (%d checks)",
            intent.side.value.upper(), intent.symbol, intent.qty, len(results),
        )
        return True, results

    def _append_block_log(
        self,
        result: RiskCheckResult,
        intent: OrderIntent,
        context: RiskContext,
    ) -> None:
        """Append a blocked-order entry to OUTPUT_DIR/risk_gate_blocks.jsonl.

        The file is capped at 1 000 lines by periodic truncation (not per-write,
        for performance).  The dashboard reads the tail of this file for display.
        Errors are swallowed so a logging failure never impacts order flow.
        """
        if not getattr(self, "side_effects", True):
            return
        try:
            log_path: Path = settings.OUTPUT_DIR / "risk_gate_blocks.jsonl"
            entry = {
                "ts": (context.timestamp or datetime.now(timezone.utc)).isoformat(),
                "check": result.check_name,
                "reason": result.reason,
                "symbol": intent.symbol,
                "side": intent.side.value,
                "qty": intent.qty,
                "strategy_id": intent.strategy_id,
            }
            with log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(entry) + "\n")
        except Exception as exc:
            logger.debug("risk_gate block log write failed (non-fatal): %s", exc)
