"""
tests/test_risk_gate.py
=======================
Unit tests for execution/risk_gate.py.

Coverage
--------
* Each of the 10 individual checks: happy path (passes), failure path (blocks).
* Conservative-pass guarantee: missing context always returns passed=True.
* Integration: run_all() short-circuits at first failure.
* Rate-limit counter: NOT incremented for blocked orders.
"""

from __future__ import annotations

import pytest
from datetime import datetime, timezone, timedelta
from zoneinfo import ZoneInfo
from unittest.mock import MagicMock

import pandas as pd

from dto_models import MacroEconomicDTO
from execution.broker_base import (
    AccountSnapshot,
    OrderIntent,
    OrderSide,
    OrderType,
    PositionSnapshot,
)
from execution.risk_gate import ACCOUNT_LEVEL_CHECKS, HaltState, PreTradeRiskGate, RiskContext
from settings import settings

_ET = ZoneInfo("America/New_York")


@pytest.fixture(autouse=True)
def _pin_hmm_regime_gate_block_mode(monkeypatch):
    """This module tests the HMM risk-off VETO, which since 2026-11-23 exists
    only in HMM_REGIME_GATE_MODE="block" (the default "size_down" sizes BUYs
    down instead; tests/test_bear_regime_size_down.py covers that mode)."""
    from settings import settings as _s
    monkeypatch.setattr(_s, "HMM_REGIME_GATE_MODE", "block")



# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _buy(symbol: str = "AAPL", qty: float = 1.0, strategy: str = "test") -> OrderIntent:
    return OrderIntent(
        strategy_id=strategy,
        symbol=symbol,
        side=OrderSide.BUY,
        qty=qty,
        order_type=OrderType.MARKET,
    )


def _sell(symbol: str = "AAPL", qty: float = 1.0, strategy: str = "test") -> OrderIntent:
    return OrderIntent(
        strategy_id=strategy,
        symbol=symbol,
        side=OrderSide.SELL,
        qty=qty,
        order_type=OrderType.MARKET,
    )


def _account(equity: float = 100_000.0) -> AccountSnapshot:
    return AccountSnapshot(equity=equity, cash=equity * 0.5, buying_power=equity * 0.5)


def _position(symbol: str, qty: float = 1.0, unrealized_pl: float = 0.0) -> PositionSnapshot:
    return PositionSnapshot(
        symbol=symbol, qty=qty, avg_entry_price=100.0,
        market_value=10_000.0, unrealized_pl=unrealized_pl,
    )


def _macro(
    *,
    kill_switch: bool = False,
    vix: float = 15.0,
    market_regime: str = "RISK ON",
    hmm_risk_on_probability: float | None = None,
    data_unavailable: bool = False,
) -> MagicMock:
    # spec=MacroEconomicDTO so attribute access this mock was never told
    # about (e.g. hmm_risk_off_block_threshold, which the real DTO never
    # defines) raises AttributeError like the real class, instead of
    # auto-vivifying a child MagicMock -- see execution/risk_gate.py's
    # hmm_regime_check for why that distinction matters.
    m = MagicMock(spec=MacroEconomicDTO)
    m.killSwitch = kill_switch
    m.vix = vix
    m.market_regime = market_regime
    m.hmm_risk_on_probability = hmm_risk_on_probability
    m.data_unavailable = data_unavailable
    return m


def _rth_timestamp() -> datetime:
    """An NYSE RTH timestamp: Wednesday noon ET → UTC."""
    return datetime(2024, 1, 17, 17, 0, 0, tzinfo=timezone.utc)  # 12:00 ET


def _afterhours_timestamp() -> datetime:
    """An after-hours timestamp: Wednesday 9 PM ET → UTC."""
    return datetime(2024, 1, 17, 2, 0, 0, tzinfo=timezone.utc)  # 21:00 ET previous day UTC


# ---------------------------------------------------------------------------
# 0. kill_switch_halt_check
# ---------------------------------------------------------------------------

class TestKillSwitchHaltCheck:
    def test_passes_when_normal(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(halt_state=HaltState.NORMAL)
        result = gate.kill_switch_halt_check(_buy(), ctx)
        assert result.passed

    def test_unknown_state_string_passes(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(halt_state="CAUTION")
        result = gate.kill_switch_halt_check(_buy(), ctx)
        assert result.passed

    def test_soft_halt_blocks_buy(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(halt_state=HaltState.SOFT_HALT, halt_reason="operator soft halt")
        result = gate.kill_switch_halt_check(_buy("AAPL"), ctx)
        assert not result.passed
        assert "SOFT_HALT active" in result.reason
        assert "BUY orders blocked" in result.reason

    def test_soft_halt_permits_sell(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(halt_state="SOFT_HALT", halt_reason="operator soft halt")
        result = gate.kill_switch_halt_check(_sell("AAPL"), ctx)
        assert result.passed
        assert "SELL allowed" in result.reason

    def test_hard_halt_blocks_both_buy_and_sell(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(halt_state=HaltState.HARD_HALT, halt_reason="manual kill switch")
        buy_res = gate.kill_switch_halt_check(_buy("AAPL"), ctx)
        assert not buy_res.passed
        assert "HARD_HALT active" in buy_res.reason

        sell_res = gate.kill_switch_halt_check(_sell("AAPL"), ctx)
        assert not sell_res.passed
        assert "HARD_HALT active" in sell_res.reason


class TestKillSwitchHaltCheckSentinels:
    """No explicit halt_state -> the check reads the GlobalKillSwitch sentinel
    files, and fails SAFE to SOFT_HALT if reading them raises."""

    def test_read_failure_fails_safe_to_soft_halt(self, monkeypatch):
        """An exception while reading the sentinels must block a BUY (never a
        silent passed=True) and must be logged."""
        import execution.risk_gate as risk_gate_module

        monkeypatch.setattr(
            risk_gate_module.GlobalKillSwitch, "is_active", lambda self: False
        )

        def _raise(self):
            raise RuntimeError("boom: simulated file-sentinel read failure")

        monkeypatch.setattr(
            risk_gate_module.GlobalKillSwitch, "is_soft_halt_active", _raise
        )

        logged_errors = []
        monkeypatch.setattr(
            risk_gate_module.logger,
            "error",
            lambda *a, **k: logged_errors.append((a, k)),
        )

        gate = PreTradeRiskGate()
        result = gate.kill_switch_halt_check(_buy(), RiskContext())

        assert not result.passed, "exception was silently swallowed as passed=True"
        assert "SOFT_HALT" in result.reason
        assert logged_errors, "logger.error() was never called -- the exception was hidden"

    def test_read_failure_still_permits_sell(self, monkeypatch):
        """The fail-safe is SOFT_HALT, not HARD_HALT, so a risk-reducing SELL
        still goes through."""
        import execution.risk_gate as risk_gate_module

        monkeypatch.setattr(
            risk_gate_module.GlobalKillSwitch, "is_active",
            lambda self: (_ for _ in ()).throw(RuntimeError("boom")),
        )

        gate = PreTradeRiskGate()
        sell_result = gate.kill_switch_halt_check(_sell(), RiskContext())
        assert sell_result.passed
        assert "SELL" in sell_result.reason or "soft" in sell_result.reason.lower()

    def test_hard_halt_sentinel_blocks_buy_and_sell(self, monkeypatch):
        import execution.risk_gate as risk_gate_module

        monkeypatch.setattr(
            risk_gate_module.GlobalKillSwitch, "is_active", lambda self: True
        )
        monkeypatch.setattr(
            risk_gate_module.GlobalKillSwitch, "reason", lambda self: "manual kill switch"
        )

        gate = PreTradeRiskGate()
        buy_result = gate.kill_switch_halt_check(_buy(), RiskContext())
        assert not buy_result.passed
        assert "HARD_HALT" in buy_result.reason

        sell_result = gate.kill_switch_halt_check(_sell(), RiskContext())
        assert not sell_result.passed
        assert "HARD_HALT" in sell_result.reason

    def test_soft_halt_sentinel_blocks_buy_permits_sell(self, monkeypatch):
        import execution.risk_gate as risk_gate_module

        monkeypatch.setattr(
            risk_gate_module.GlobalKillSwitch, "is_active", lambda self: False
        )
        monkeypatch.setattr(
            risk_gate_module.GlobalKillSwitch, "is_soft_halt_active", lambda self: True
        )
        monkeypatch.setattr(
            risk_gate_module.GlobalKillSwitch, "soft_halt_reason", lambda self: "operator soft halt"
        )

        gate = PreTradeRiskGate()
        buy_result = gate.kill_switch_halt_check(_buy(), RiskContext())
        assert not buy_result.passed
        assert "operator soft halt" in buy_result.reason

        sell_result = gate.kill_switch_halt_check(_sell(), RiskContext())
        assert sell_result.passed

    def test_all_clear_passes(self, monkeypatch):
        import execution.risk_gate as risk_gate_module

        monkeypatch.setattr(
            risk_gate_module.GlobalKillSwitch, "is_active", lambda self: False
        )
        monkeypatch.setattr(
            risk_gate_module.GlobalKillSwitch, "is_soft_halt_active", lambda self: False
        )

        gate = PreTradeRiskGate()
        result = gate.kill_switch_halt_check(_buy(), RiskContext())
        assert result.passed


class TestKillSwitchHaltRealSentinels:
    """run_all() against real GlobalKillSwitch sentinel files (no monkeypatched
    methods): the path every production order takes."""

    def _gate_with_sentinels(self, monkeypatch, tmp_path):
        import execution.risk_gate as risk_gate_module
        from execution.kill_switch import GlobalKillSwitch as RealKS

        ks = RealKS(sentinel_file=tmp_path / "KILL_SWITCH", soft_halt_file=tmp_path / "SOFT_HALT")
        monkeypatch.setattr(risk_gate_module, "GlobalKillSwitch", lambda *a, **k: ks)
        return PreTradeRiskGate(enforce_market_hours=False), ks

    def test_soft_halt_file_blocks_buy_and_alerts(self, monkeypatch, tmp_path):
        from unittest import mock

        gate, ks = self._gate_with_sentinels(monkeypatch, tmp_path)
        with mock.patch("observability.alerts.send_alert"):
            ks.activate_soft_halt(reason="operator soft halt")
        with mock.patch("observability.alerts.send_alert") as m_alert:
            passed, results = gate.run_all(_buy("NVDA"), RiskContext())
        assert not passed
        assert results[0].check_name == "kill_switch_halt"
        assert "operator soft halt" in results[0].reason
        args, kwargs = m_alert.call_args
        assert args[0] == "WARNING"
        assert "Kill-switch SOFT_HALT blocked order for NVDA" in args[1]
        assert kwargs["dedup_key"] == "kill_switch_halt"

    def test_no_sentinels_passes_check_zero(self, monkeypatch, tmp_path):
        gate, _ = self._gate_with_sentinels(monkeypatch, tmp_path)
        result = gate.kill_switch_halt_check(_buy("NVDA"), RiskContext())
        assert result.passed
        assert result.check_name == "kill_switch_halt"


# ---------------------------------------------------------------------------
# 1. max_position_size_check
# ---------------------------------------------------------------------------

class TestMaxPositionSizeCheck:
    def test_passes_within_limit(self):
        gate = PreTradeRiskGate(max_position_size_pct=0.10)
        ctx = RiskContext(
            account=_account(100_000),
            current_prices={"AAPL": 150.0},
        )
        result = gate.max_position_size_check(_buy("AAPL", qty=5), ctx)
        assert result.passed  # 5*150 = 750 < 10% of 100k = 10k

    def test_fails_over_limit(self):
        gate = PreTradeRiskGate(max_position_size_pct=0.05)
        ctx = RiskContext(
            account=_account(100_000),
            current_prices={"AAPL": 150.0},
        )
        result = gate.max_position_size_check(_buy("AAPL", qty=100), ctx)
        assert not result.passed  # 100*150 = 15k > 5% of 100k = 5k

    def test_conservative_pass_no_account(self):
        gate = PreTradeRiskGate()
        result = gate.max_position_size_check(_buy(), RiskContext())
        assert result.passed

    def test_conservative_pass_no_price(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(account=_account(100_000))
        result = gate.max_position_size_check(_buy("AAPL"), ctx)
        assert result.passed

    def test_sell_skips_position_size_check_even_over_the_cap(self):
        """A SELL that would trip the notional cap on a BUY must still pass --
        this check exists to cap NEW long exposure, not to block an operator
        from exiting an existing position (Finding 3)."""
        gate = PreTradeRiskGate(max_position_size_pct=0.05)
        ctx = RiskContext(
            account=_account(100_000),
            current_prices={"AAPL": 150.0},
        )
        # Same qty/price that test_fails_over_limit blocks for a BUY.
        result = gate.max_position_size_check(_sell("AAPL", qty=100), ctx)
        assert result.passed
        assert "SELL" in result.reason


# ---------------------------------------------------------------------------
# 2. portfolio_heat_check
# ---------------------------------------------------------------------------

class TestPortfolioHeatCheck:
    def test_passes_low_heat(self):
        gate = PreTradeRiskGate(max_portfolio_heat=0.06)
        ctx = RiskContext(
            open_positions=[_position("MSFT", unrealized_pl=-500.0)],
            account=_account(100_000),
        )
        result = gate.portfolio_heat_check(_buy(), ctx)
        assert result.passed  # 500/100000 = 0.5% < 6%

    def test_fails_high_heat(self):
        gate = PreTradeRiskGate(max_portfolio_heat=0.06)
        ctx = RiskContext(
            open_positions=[_position("MSFT", unrealized_pl=-7000.0)],
            account=_account(100_000),
        )
        result = gate.portfolio_heat_check(_buy(), ctx)
        assert not result.passed  # 7000/100000 = 7% > 6%

    def test_sell_skips_heat_check(self):
        gate = PreTradeRiskGate(max_portfolio_heat=0.001)
        ctx = RiskContext(
            open_positions=[_position("AAPL", unrealized_pl=-50_000.0)],
            account=_account(100_000),
        )
        result = gate.portfolio_heat_check(_sell(), ctx)
        assert result.passed

    def test_conservative_pass_no_account(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(open_positions=[_position("X", unrealized_pl=-100.0)])
        result = gate.portfolio_heat_check(_buy(), ctx)
        assert result.passed


def _estimated(symbol: str) -> PositionSnapshot:
    """A paper position with no live quote: marked at cost, unrealized 0."""
    return PositionSnapshot(
        symbol=symbol, qty=10.0, avg_entry_price=100.0, market_value=1_000.0,
        unrealized_pl=0.0, mark_is_estimated=True,
    )


class TestEstimatedMarksFailClosedForBuys:
    """data/paper_account_store.py marks an unpriced position at cost
    (mark_is_estimated=True), so its unrealized P&L reads 0 -- not a measured
    "no loss". Over RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION (here $1,000 of
    $100,000 = 1% > 0.5%) a BUY against such a book is still blocked by both
    checks that read marked values; SELLs are unaffected. Within the limit
    the positions are written down to $0 instead
    (tests/test_risk_gate_unpriced_marks.py)."""

    def _ctx(self):
        # Without the flag this book is 500/100000 = 0.5% heat (a pass).
        return RiskContext(
            open_positions=[_position("MSFT", unrealized_pl=-500.0), _estimated("ZZZ")],
            account=_account(100_000),
            current_prices={"AAPL": 100.0},
        )

    def test_heat_check_blocks_buy(self):
        result = PreTradeRiskGate(max_portfolio_heat=0.06, max_unpriced_equity_fraction=0.005
                                  ).portfolio_heat_check(_buy(), self._ctx())
        assert not result.passed
        assert "ZZZ" in result.reason and "failing closed" in result.reason

    def test_position_size_check_blocks_buy(self):
        result = PreTradeRiskGate(max_position_size_pct=0.5, max_unpriced_equity_fraction=0.005
                                  ).max_position_size_check(_buy(), self._ctx())
        assert not result.passed
        assert "ZZZ" in result.reason

    def test_sells_pass_both_checks(self):
        gate = PreTradeRiskGate(max_portfolio_heat=0.06, max_position_size_pct=0.5)
        assert gate.portfolio_heat_check(_sell(), self._ctx()).passed
        assert gate.max_position_size_check(_sell(), self._ctx()).passed

    def test_all_live_marks_unchanged(self):
        gate = PreTradeRiskGate(max_portfolio_heat=0.06, max_position_size_pct=0.5)
        ctx = RiskContext(
            open_positions=[_position("MSFT", unrealized_pl=-500.0)],
            account=_account(100_000), current_prices={"AAPL": 100.0},
        )
        assert gate.portfolio_heat_check(_buy(), ctx).passed
        assert gate.max_position_size_check(_buy(), ctx).passed


class TestPortfolioHeatAlertDispatch:
    """Phase O3: a blocked portfolio_heat_check must fire a WARNING alert via
    observability.alerts.send_alert; a passing check must not (that would be
    an alert storm, not a warning)."""

    def test_fails_high_heat_calls_send_alert_warning(self):
        from unittest import mock
        gate = PreTradeRiskGate(max_portfolio_heat=0.06)
        ctx = RiskContext(
            open_positions=[_position("MSFT", unrealized_pl=-7000.0)],
            account=_account(100_000),
        )
        with mock.patch("observability.alerts.send_alert") as m_alert:
            result = gate.portfolio_heat_check(_buy("AAPL"), ctx)
        assert not result.passed
        assert m_alert.called
        args, kwargs = m_alert.call_args
        assert args[0] == "WARNING"
        assert kwargs.get("dedup_key") == "portfolio_heat"

    def test_passes_low_heat_does_not_call_send_alert(self):
        from unittest import mock
        gate = PreTradeRiskGate(max_portfolio_heat=0.06)
        ctx = RiskContext(
            open_positions=[_position("MSFT", unrealized_pl=-500.0)],
            account=_account(100_000),
        )
        with mock.patch("observability.alerts.send_alert") as m_alert:
            result = gate.portfolio_heat_check(_buy(), ctx)
        assert result.passed
        assert not m_alert.called

    def test_raising_send_alert_does_not_break_the_check_verdict(self):
        """A broken alert channel must never change the risk-gate's own verdict."""
        from unittest import mock
        gate = PreTradeRiskGate(max_portfolio_heat=0.06)
        ctx = RiskContext(
            open_positions=[_position("MSFT", unrealized_pl=-7000.0)],
            account=_account(100_000),
        )
        with mock.patch(
            "observability.alerts.send_alert", side_effect=RuntimeError("webhook down")
        ):
            result = gate.portfolio_heat_check(_buy(), ctx)  # must not raise
        assert not result.passed


# ---------------------------------------------------------------------------
# 3. max_correlation_check
# ---------------------------------------------------------------------------

class TestMaxCorrelationCheck:
    def _corr_df(self, r: float, sym_a: str = "AAPL", sym_b: str = "MSFT") -> pd.DataFrame:
        """Build a 50-row DataFrame where two columns have correlation ≈ r."""
        import numpy as np
        rng = np.random.default_rng(42)
        base = rng.standard_normal(50)
        noise = rng.standard_normal(50)
        b_col = r * base + (1 - abs(r)) ** 0.5 * noise
        return pd.DataFrame({sym_a: base, sym_b: b_col})

    def test_passes_low_correlation(self):
        gate = PreTradeRiskGate(max_correlation=0.85)
        ctx = RiskContext(
            open_positions=[_position("MSFT")],
            returns_df=self._corr_df(0.3),
        )
        result = gate.max_correlation_check(_buy("AAPL"), ctx)
        assert result.passed

    def test_fails_high_positive_correlation(self):
        gate = PreTradeRiskGate(max_correlation=0.85)
        ctx = RiskContext(
            open_positions=[_position("MSFT")],
            returns_df=self._corr_df(0.95),
        )
        result = gate.max_correlation_check(_buy("AAPL"), ctx)
        assert not result.passed

    def test_fails_high_negative_correlation(self):
        gate = PreTradeRiskGate(max_correlation=0.85)
        ctx = RiskContext(
            open_positions=[_position("MSFT")],
            returns_df=self._corr_df(-0.95),
        )
        result = gate.max_correlation_check(_buy("AAPL"), ctx)
        assert not result.passed  # |r| = 0.95 > 0.85

    def test_conservative_pass_no_returns(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(open_positions=[_position("MSFT")])
        result = gate.max_correlation_check(_buy("AAPL"), ctx)
        assert result.passed

    def test_conservative_pass_symbol_not_in_returns(self):
        gate = PreTradeRiskGate(max_correlation=0.50)
        ctx = RiskContext(
            open_positions=[_position("MSFT")],
            returns_df=self._corr_df(0.99, "GOOG", "MSFT"),
        )
        result = gate.max_correlation_check(_buy("AAPL"), ctx)
        assert result.passed  # AAPL not in returns_df


class TestCorrelationAlertDispatch:
    """Phase O3: a blocked max_correlation_check must fire a WARNING alert via
    observability.alerts.send_alert; a passing check must not."""

    def _corr_df(self, r: float, sym_a: str = "AAPL", sym_b: str = "MSFT") -> pd.DataFrame:
        import numpy as np
        rng = np.random.default_rng(42)
        base = rng.standard_normal(50)
        noise = rng.standard_normal(50)
        b_col = r * base + (1 - abs(r)) ** 0.5 * noise
        return pd.DataFrame({sym_a: base, sym_b: b_col})

    def test_fails_high_correlation_calls_send_alert_warning(self):
        from unittest import mock
        gate = PreTradeRiskGate(max_correlation=0.85)
        ctx = RiskContext(
            open_positions=[_position("MSFT")],
            returns_df=self._corr_df(0.95),
        )
        with mock.patch("observability.alerts.send_alert") as m_alert:
            result = gate.max_correlation_check(_buy("AAPL"), ctx)
        assert not result.passed
        assert m_alert.called
        args, kwargs = m_alert.call_args
        assert args[0] == "WARNING"
        assert kwargs.get("dedup_key") == "correlation_concentration"

    def test_passes_low_correlation_does_not_call_send_alert(self):
        from unittest import mock
        gate = PreTradeRiskGate(max_correlation=0.85)
        ctx = RiskContext(
            open_positions=[_position("MSFT")],
            returns_df=self._corr_df(0.3),
        )
        with mock.patch("observability.alerts.send_alert") as m_alert:
            result = gate.max_correlation_check(_buy("AAPL"), ctx)
        assert result.passed
        assert not m_alert.called

    def test_raising_send_alert_does_not_break_the_check_verdict(self):
        from unittest import mock
        gate = PreTradeRiskGate(max_correlation=0.85)
        ctx = RiskContext(
            open_positions=[_position("MSFT")],
            returns_df=self._corr_df(0.95),
        )
        with mock.patch(
            "observability.alerts.send_alert", side_effect=RuntimeError("webhook down")
        ):
            result = gate.max_correlation_check(_buy("AAPL"), ctx)  # must not raise
        assert not result.passed


# ---------------------------------------------------------------------------
# 4. daily_loss_limit_check
# ---------------------------------------------------------------------------

class TestDailyLossLimitCheck:
    def test_passes_small_loss(self):
        gate = PreTradeRiskGate(daily_loss_limit_pct=0.02)
        ctx = RiskContext(
            start_of_day_equity=100_000.0,
            account=_account(99_500.0),  # -0.5% — within limit
        )
        result = gate.daily_loss_limit_check(_buy(), ctx)
        assert result.passed

    def test_fails_large_loss(self):
        gate = PreTradeRiskGate(daily_loss_limit_pct=0.02)
        ctx = RiskContext(
            start_of_day_equity=100_000.0,
            account=_account(97_500.0),  # -2.5% > 2% limit
        )
        result = gate.daily_loss_limit_check(_buy(), ctx)
        assert not result.passed

    def test_sell_skips_loss_limit(self):
        gate = PreTradeRiskGate(daily_loss_limit_pct=0.001)
        ctx = RiskContext(
            start_of_day_equity=100_000.0,
            account=_account(50_000.0),  # huge loss
        )
        result = gate.daily_loss_limit_check(_sell(), ctx)
        assert result.passed

    # Operator decision (2026-11): a missing start-of-day equity fails CLOSED
    # for a BUY (it used to pass, so the limit never ran on the paper path);
    # a SELL still passes.
    def test_missing_start_equity_blocks_buy(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(account=_account(95_000.0))
        result = gate.daily_loss_limit_check(_buy(), ctx)
        assert not result.passed
        assert "start-of-day equity unavailable" in result.reason

    def test_missing_start_equity_still_allows_sell(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(account=_account(95_000.0))
        assert gate.daily_loss_limit_check(_sell(), ctx).passed

    @pytest.mark.parametrize("sod", [0.0, -5.0, float("nan"), float("inf")])
    def test_unusable_start_equity_blocks_buy(self, sod):
        gate = PreTradeRiskGate()
        ctx = RiskContext(account=_account(95_000.0), start_of_day_equity=sod)
        assert not gate.daily_loss_limit_check(_buy(), ctx).passed

    def test_missing_current_equity_blocks_buy(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(account=None, start_of_day_equity=100_000.0)
        result = gate.daily_loss_limit_check(_buy(), ctx)
        assert not result.passed
        assert "current account equity unavailable" in result.reason

    def test_hand_worked_breach_and_pass(self):
        # SOD $100,000, limit 2%: $97,999 is -2.001% -> block; $98,001 passes.
        gate = PreTradeRiskGate(daily_loss_limit_pct=0.02)
        breach = RiskContext(account=_account(97_999.0), start_of_day_equity=100_000.0)
        ok = RiskContext(account=_account(98_001.0), start_of_day_equity=100_000.0)
        assert not gate.daily_loss_limit_check(_buy(), breach).passed
        assert gate.daily_loss_limit_check(_buy(), ok).passed


# ---------------------------------------------------------------------------
# 5. macro_kill_switch_check
# ---------------------------------------------------------------------------

class TestMacroKillSwitchCheck:
    @pytest.fixture(autouse=True)
    def _macro_regime_gate_enabled(self, monkeypatch):
        """Pin the operator-controlled gate to enabled (the class default) so
        these tests exercise the real macro kill-switch logic regardless of
        the ambient .env's MACRO_REGIME_GATE_ENABLED value (this check is a
        no-op pass-through when the operator has disabled the gate)."""
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True)

    def test_passes_when_not_active(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(macro=_macro(kill_switch=False))
        result = gate.macro_kill_switch_check(_buy(), ctx)
        assert result.passed

    def test_fails_when_active(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(macro=_macro(kill_switch=True, vix=35.0))
        result = gate.macro_kill_switch_check(_buy(), ctx)
        assert not result.passed

    def test_sell_skips_macro_kill_switch(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(macro=_macro(kill_switch=True))
        result = gate.macro_kill_switch_check(_sell(), ctx)
        assert result.passed

    def test_conservative_pass_no_macro(self):
        gate = PreTradeRiskGate()
        result = gate.macro_kill_switch_check(_buy(), RiskContext())
        assert result.passed

    def test_gate_off_still_blocks_a_buy_on_missing_macro_data(self, monkeypatch):
        """Turning the regime veto off is not permission to buy blind: the
        paper sleeves rely on this check for missing macro data."""
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", False)
        gate = PreTradeRiskGate()
        ctx = RiskContext(macro=_macro(kill_switch=True, data_unavailable=True,
                                       market_regime="RECESSION"))
        result = gate.macro_kill_switch_check(_buy(), ctx)
        assert not result.passed
        assert "macro data unavailable, failing closed" in result.reason
        assert gate.macro_kill_switch_check(_sell(), ctx).passed
        measured = RiskContext(macro=_macro(kill_switch=True, vix=35.0))
        assert gate.macro_kill_switch_check(_buy(), measured).passed

    def test_fails_when_data_unavailable_even_with_otherwise_benign_macro(self):
        """End-to-end regression guard: a MacroEconomicDTO whose
        data_unavailable=True forces killSwitch=True by construction (see
        dto_models.py) -- this proves that alone is sufficient to block a
        BUY order through this existing, UNMODIFIED check, with zero code
        changes needed here. kill_switch=True below only mirrors what the
        real DTO's killSwitch property would compute; this check reads
        killSwitch directly, not data_unavailable itself."""
        gate = PreTradeRiskGate()
        ctx = RiskContext(macro=_macro(kill_switch=True, vix=15.0, data_unavailable=True))
        result = gate.macro_kill_switch_check(_buy(), ctx)
        assert not result.passed


# ---------------------------------------------------------------------------
# 6. hmm_regime_check
# ---------------------------------------------------------------------------

class TestHmmRegimeCheck:
    def test_passes_low_risk_off(self):
        gate = PreTradeRiskGate(hmm_risk_off_block_threshold=0.80)
        ctx = RiskContext(macro=_macro(hmm_risk_on_probability=0.60))  # risk_off = 0.40
        result = gate.hmm_regime_check(_buy(), ctx)
        assert result.passed

    def test_fails_high_risk_off(self):
        gate = PreTradeRiskGate(hmm_risk_off_block_threshold=0.80)
        ctx = RiskContext(macro=_macro(hmm_risk_on_probability=0.10))  # risk_off = 0.90
        result = gate.hmm_regime_check(_buy(), ctx)
        assert not result.passed

    def test_sell_skips_hmm(self):
        gate = PreTradeRiskGate(hmm_risk_off_block_threshold=0.10)
        ctx = RiskContext(macro=_macro(hmm_risk_on_probability=0.05))
        result = gate.hmm_regime_check(_sell(), ctx)
        assert result.passed

    def test_conservative_pass_no_hmm_probability(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(macro=_macro(hmm_risk_on_probability=None))
        result = gate.hmm_regime_check(_buy(), ctx)
        assert result.passed

    def test_conservative_pass_no_macro(self):
        gate = PreTradeRiskGate()
        result = gate.hmm_regime_check(_buy(), RiskContext())
        assert result.passed


# ---------------------------------------------------------------------------
# 7. stress_scenario_check
# ---------------------------------------------------------------------------

class TestStressScenarioCheck:
    def test_passes_non_premium_strategy(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(
            macro=_macro(vix=40.0),
            is_premium_sell_strategy=False,
        )
        result = gate.stress_scenario_check(_buy(), ctx)
        assert result.passed

    def test_passes_premium_strategy_low_vix(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(
            macro=_macro(vix=20.0),
            is_premium_sell_strategy=True,
        )
        result = gate.stress_scenario_check(_buy(), ctx)
        assert result.passed

    def test_fails_premium_strategy_high_vix(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(
            macro=_macro(vix=35.0),
            is_premium_sell_strategy=True,
        )
        result = gate.stress_scenario_check(_buy(), ctx)
        assert not result.passed

    def test_conservative_pass_premium_no_macro(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(is_premium_sell_strategy=True)
        result = gate.stress_scenario_check(_buy(), ctx)
        assert result.passed

    def test_fails_premium_strategy_when_data_unavailable_despite_benign_vix(self):
        """CONSTRAINT #4/#6 regression guard: this check reads context.macro.vix
        directly and bypasses killSwitch entirely, so it must independently
        check data_unavailable -- a FRED outage substituting a benign VIX
        default (e.g. 15.0) must not wave through the highest tail-risk
        strategy class (premium selling)."""
        gate = PreTradeRiskGate()
        ctx = RiskContext(
            macro=_macro(vix=15.0, data_unavailable=True),
            is_premium_sell_strategy=True,
        )
        result = gate.stress_scenario_check(_buy(), ctx)
        assert not result.passed

    def test_passes_premium_strategy_when_data_available_and_vix_benign(self):
        """data_unavailable=False (the default) must not change today's
        exact behavior -- byte-identical regression guard."""
        gate = PreTradeRiskGate()
        ctx = RiskContext(
            macro=_macro(vix=15.0, data_unavailable=False),
            is_premium_sell_strategy=True,
        )
        result = gate.stress_scenario_check(_buy(), ctx)
        assert result.passed

    def test_passes_premium_strategy_when_macro_object_lacks_data_unavailable_attr(self):
        """A context.macro built by older code (or test code) without the
        data_unavailable attribute at all must degrade to False via getattr,
        not raise -- confirms the defensive-getattr style matches
        hmm_regime_check's existing convention in this same file."""
        gate = PreTradeRiskGate()
        bare_macro = MagicMock(spec=["vix"])  # deliberately no data_unavailable attr
        bare_macro.vix = 15.0
        ctx = RiskContext(macro=bare_macro, is_premium_sell_strategy=True)
        result = gate.stress_scenario_check(_buy(), ctx)
        assert result.passed


# ---------------------------------------------------------------------------
# 8. market_hours_check
# ---------------------------------------------------------------------------

class TestMarketHoursCheck:
    def test_passes_during_rth(self):
        gate = PreTradeRiskGate(enforce_market_hours=True)
        ctx = RiskContext(timestamp=_rth_timestamp())
        result = gate.market_hours_check(_buy(), ctx)
        assert result.passed

    def test_fails_after_hours(self):
        gate = PreTradeRiskGate(enforce_market_hours=True)
        # 21:00 ET = 02:00 UTC next day
        after_hours = datetime(2024, 1, 18, 2, 0, 0, tzinfo=timezone.utc)
        ctx = RiskContext(timestamp=after_hours)
        result = gate.market_hours_check(_buy(), ctx)
        assert not result.passed

    def test_passes_when_enforcement_disabled(self):
        gate = PreTradeRiskGate(enforce_market_hours=False)
        after_hours = datetime(2024, 1, 18, 2, 0, 0, tzinfo=timezone.utc)
        ctx = RiskContext(timestamp=after_hours)
        result = gate.market_hours_check(_buy(), ctx)
        assert result.passed

    def test_market_open_at_930(self):
        gate = PreTradeRiskGate(enforce_market_hours=True)
        # 09:30 ET = 14:30 UTC (winter)
        open_time = datetime(2024, 1, 17, 14, 30, 0, tzinfo=timezone.utc)
        ctx = RiskContext(timestamp=open_time)
        result = gate.market_hours_check(_buy(), ctx)
        assert result.passed

    def test_market_closed_at_1601(self):
        gate = PreTradeRiskGate(enforce_market_hours=True)
        # 16:01 ET = 21:01 UTC (winter)
        after_close = datetime(2024, 1, 17, 21, 1, 0, tzinfo=timezone.utc)
        ctx = RiskContext(timestamp=after_close)
        result = gate.market_hours_check(_buy(), ctx)
        assert not result.passed


class TestMarketHoursPaperExtendedSession:
    """RiskContext.paper_session: paper extended hours only; default unchanged.

    The extended pass needs context.paper_session == intent.session in
    {"pre","post"}, PAPER_TRADING and the WALL
    clock (execution.risk_gate._wall_clock_utc, patched here) in that session;
    anything else is the unchanged RTH rule."""

    _PRE = datetime(2024, 1, 17, 12, 0, 0, tzinfo=timezone.utc)  # Wed 07:00 ET
    _POST = datetime(2024, 1, 17, 22, 0, 0, tzinfo=timezone.utc)  # Wed 17:00 ET

    @pytest.fixture(autouse=True)
    def _enabled(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_TRADING", True)
        # Default: the wall clock is the context time; tests override.
        self._wall = None
        monkeypatch.setattr("execution.risk_gate._wall_clock_utc", lambda: self._wall)

    def _gate(self):
        return PreTradeRiskGate(enforce_market_hours=True)

    @staticmethod
    def _ext_buy(session):
        i = _buy()
        i.session = session
        return i

    def _check(self, session, ctx_session, ts, wall=None):
        self._wall = wall or ts
        return self._gate().market_hours_check(
            self._ext_buy(session), RiskContext(timestamp=ts, paper_session=ctx_session))

    def test_pre_session_passes_when_clock_agrees(self, monkeypatch):
        monkeypatch.setattr("shared.market_hours.paper_session", lambda now, **kw: "pre")
        r = self._check("pre", "pre", self._PRE)
        assert r.passed
        assert r.reason == "paper extended session pre: 07:00 ET"

    def test_post_session_passes_when_clock_agrees(self, monkeypatch):
        monkeypatch.setattr("shared.market_hours.paper_session", lambda now, **kw: "post")
        assert self._check("post", "post", self._POST).passed

    def test_mismatch_blocks_and_digest_parser_still_matches(self, monkeypatch):
        from execution.gate_digest import _p_market_hours

        monkeypatch.setattr("shared.market_hours.paper_session", lambda now, **kw: "post")
        r = self._check("pre", "pre", self._PRE)
        assert not r.passed
        assert r.reason.startswith("market closed:")
        class _Out:
            pass
        assert _p_market_hours(r.reason, _Out()) is True

    def test_closed_clock_blocks(self, monkeypatch):
        monkeypatch.setattr("shared.market_hours.paper_session", lambda now, **kw: None)
        assert not self._check("pre", "pre", self._PRE).passed

    def test_clock_failure_fails_closed(self, monkeypatch):
        def boom(now, **kw):
            raise RuntimeError("calendar")

        monkeypatch.setattr("shared.market_hours.paper_session", boom)
        r = self._check("pre", "pre", self._PRE)
        assert not r.passed and r.reason.startswith("market closed:")

    def test_intent_session_mismatch_uses_rth_rule(self, monkeypatch):
        seen = []
        monkeypatch.setattr("shared.market_hours.paper_session",
                            lambda now, **kw: seen.append(now) or "pre")
        for intent_session in (None, "post", "regular"):
            r = self._check(intent_session, "pre", self._PRE)
            assert not r.passed
            assert "outside RTH (09:30" in r.reason
        assert seen == []  # the session clock is never consulted

    def test_not_paper_trading_blocks(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_TRADING", False)
        monkeypatch.setattr("shared.market_hours.paper_session", lambda now, **kw: "pre")
        r = self._check("pre", "pre", self._PRE)
        assert not r.passed and "outside RTH (09:30" in r.reason

    def test_uses_wall_clock_not_context_timestamp(self, monkeypatch):
        # Real session clock, regular session closed (no network).
        monkeypatch.setattr("shared.market_hours.is_us_market_open_now", lambda now: False)
        seen = []
        import shared.market_hours as mh
        real = mh.paper_session
        monkeypatch.setattr(mh, "paper_session", lambda now, **kw: seen.append(now) or real(now, **kw))
        ctx_ts = datetime(2026, 11, 30, 19, 55, tzinfo=_ET).astimezone(timezone.utc)
        wall = datetime(2026, 11, 30, 20, 10, tzinfo=_ET).astimezone(timezone.utc)
        r = self._check("post", "post", ctx_ts, wall=wall)
        assert not r.passed
        assert r.reason.startswith("market closed:")
        assert seen == [wall]
        ok = self._check("post", "post", ctx_ts, wall=ctx_ts)
        assert ok.passed and ok.reason == "paper extended session post: 19:55 ET"

    def test_default_context_blocks_premarket_like_before(self):
        # The Robinhood queue never sets paper_session: 07:00 ET stays blocked.
        r = self._gate().market_hours_check(_buy(), RiskContext(timestamp=self._PRE))
        assert not r.passed
        assert "outside RTH (09:30" in r.reason

    def test_regular_label_does_not_relax_rth(self, monkeypatch):
        monkeypatch.setattr("shared.market_hours.paper_session", lambda now, **kw: "pre")
        assert not self._check("regular", "regular", self._PRE).passed

    def test_rth_unchanged_with_paper_session_none(self):
        assert self._gate().market_hours_check(_buy(), RiskContext(timestamp=_rth_timestamp())).passed

    def test_extended_pass_never_reads_network_market_hours(self, monkeypatch):
        # The gate runs inside OrderManager's async submit: it must use the
        # offline regular-session reading, never is_us_market_open_now (FMP).
        calls = []

        def network(now):
            calls.append(now)
            raise AssertionError("risk gate must not call is_us_market_open_now")

        monkeypatch.setattr("shared.market_hours.is_us_market_open_now", network)
        pre = datetime(2026, 11, 30, 7, 0, tzinfo=_ET).astimezone(timezone.utc)
        r = self._check("pre", "pre", pre)
        assert r.passed and r.reason == "paper extended session pre: 07:00 ET"
        post = datetime(2026, 11, 30, 17, 0, tzinfo=_ET).astimezone(timezone.utc)
        assert self._check("post", "post", post).passed
        # Inside RTH the offline reading says open -> "regular": a pre intent blocks.
        rth = datetime(2026, 11, 30, 11, 0, tzinfo=_ET).astimezone(timezone.utc)
        self._wall = rth
        assert self._gate().market_hours_check(
            self._ext_buy("pre"), RiskContext(timestamp=self._PRE, paper_session="pre")).passed is False
        assert calls == []

    def test_offline_reading_is_passed_to_session_clock(self, monkeypatch):
        seen = []
        monkeypatch.setattr("shared.market_hours.offline_us_market_open", lambda now: "OFFLINE")
        monkeypatch.setattr("shared.market_hours.paper_session",
                            lambda now, **kw: seen.append(kw) or "pre")
        assert self._check("pre", "pre", self._PRE).passed
        assert seen == [{"regular_open": "OFFLINE"}]

    def test_not_paper_trading_blocks_with_real_session_clock(self, monkeypatch):
        monkeypatch.setattr(settings, "PAPER_TRADING", False)
        pre = datetime(2026, 11, 30, 7, 0, tzinfo=_ET).astimezone(timezone.utc)
        r = self._check("pre", "pre", pre)
        assert not r.passed and "outside RTH (09:30" in r.reason

    def test_intent_without_session_blocked_under_pre_context_real_clock(self):
        pre = datetime(2026, 11, 30, 7, 0, tzinfo=_ET).astimezone(timezone.utc)
        r = self._check(None, "pre", pre)
        assert not r.passed and "outside RTH (09:30" in r.reason

    def test_queue_builder_never_sets_paper_session(self):
        import pathlib

        src = pathlib.Path(__file__).resolve().parents[1] / "execution" / "queue_builder.py"
        text = src.read_text()
        assert "paper_session" not in text
        assert "session=" not in text


# ---------------------------------------------------------------------------
# 9. minimum_validation_check
# ---------------------------------------------------------------------------

class TestMinimumValidationCheck:
    def test_passes_deployable_strategy(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(validation_reports={"strat_a": True})
        result = gate.minimum_validation_check(_buy(strategy="strat_a"), ctx)
        assert result.passed

    def test_fails_non_deployable_strategy(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(validation_reports={"strat_a": False})
        result = gate.minimum_validation_check(_buy(strategy="strat_a"), ctx)
        assert not result.passed

    def test_conservative_pass_unknown_strategy(self):
        gate = PreTradeRiskGate(require_validation_report=False)
        ctx = RiskContext(validation_reports={})
        result = gate.minimum_validation_check(_buy(strategy="unknown"), ctx)
        assert result.passed

    def test_fails_unknown_strategy_when_required(self):
        gate = PreTradeRiskGate(require_validation_report=True)
        ctx = RiskContext(validation_reports={})
        result = gate.minimum_validation_check(_buy(strategy="unknown"), ctx)
        assert not result.passed

    def test_sell_passes_even_when_strategy_not_deployable(self):
        # A failed validation stops new risk; it must never trap a position
        # (signal exits, ATR stops and RISK REDUCE are SELLs).
        gate = PreTradeRiskGate()
        ctx = RiskContext(validation_reports={"main_pipeline": False})
        result = gate.minimum_validation_check(_sell(strategy="main_pipeline"), ctx)
        assert result.passed
        assert "exits are never blocked" in result.reason

    def test_sell_passes_unknown_strategy_even_when_required(self):
        gate = PreTradeRiskGate(require_validation_report=True)
        result = gate.minimum_validation_check(_sell(strategy="unknown"), RiskContext())
        assert result.passed

    def test_buy_still_blocked_when_not_deployable(self):
        gate = PreTradeRiskGate()
        ctx = RiskContext(validation_reports={"main_pipeline": False})
        assert not gate.minimum_validation_check(_buy(strategy="main_pipeline"), ctx).passed


# ---------------------------------------------------------------------------
# 10. max_order_rate_check
# ---------------------------------------------------------------------------

class TestMaxOrderRateCheck:
    def test_passes_within_rate(self):
        gate = PreTradeRiskGate(max_order_rate_per_min=5)
        now = datetime(2024, 1, 17, 15, 0, 0, tzinfo=timezone.utc)
        ctx = RiskContext(timestamp=now)
        for _ in range(4):
            result = gate.max_order_rate_check(_buy(), ctx)
            assert result.passed

    def test_fails_over_rate(self):
        gate = PreTradeRiskGate(max_order_rate_per_min=3)
        now = datetime(2024, 1, 17, 15, 0, 0, tzinfo=timezone.utc)
        ctx = RiskContext(timestamp=now)
        for _ in range(3):
            gate.max_order_rate_check(_buy(), ctx)
        result = gate.max_order_rate_check(_buy(), ctx)
        assert not result.passed

    def test_window_resets_after_60s(self):
        gate = PreTradeRiskGate(max_order_rate_per_min=2)
        t0 = datetime(2024, 1, 17, 15, 0, 0, tzinfo=timezone.utc)
        ctx0 = RiskContext(timestamp=t0)
        gate.max_order_rate_check(_buy(), ctx0)
        gate.max_order_rate_check(_buy(), ctx0)
        # 70 seconds later — old timestamps have expired
        t1 = t0 + timedelta(seconds=70)
        ctx1 = RiskContext(timestamp=t1)
        result = gate.max_order_rate_check(_buy(), ctx1)
        assert result.passed


# ---------------------------------------------------------------------------
# Integration: run_all()
# ---------------------------------------------------------------------------

class TestRunAll:
    @pytest.fixture(autouse=True)
    def _macro_regime_gate_enabled(self, monkeypatch):
        """See TestMacroKillSwitchCheck._macro_regime_gate_enabled — several
        of these integration tests trigger the macro check specifically and
        need it enabled regardless of the ambient .env value."""
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True)

    def _valid_context(self) -> RiskContext:
        """A context that passes all checks."""
        return RiskContext(
            macro=_macro(kill_switch=False, vix=15.0, hmm_risk_on_probability=0.70),
            account=_account(100_000.0),
            open_positions=[],
            current_prices={"AAPL": 150.0},
            start_of_day_equity=100_000.0,
            validation_reports={"test": True},
            is_premium_sell_strategy=False,
            timestamp=_rth_timestamp(),
        )

    def test_all_pass(self):
        gate = PreTradeRiskGate(enforce_market_hours=True)
        passed, results = gate.run_all(_buy(), self._valid_context())
        assert passed
        assert all(r.passed for r in results)
        assert len(results) == 11  # all 11 checks ran (Check #0 through Check #10)

    def test_short_circuit_on_first_failure(self):
        gate = PreTradeRiskGate(enforce_market_hours=True)
        # Trigger macro kill switch (check 5, 0-indexed pos 5); checks 6–10 must not run
        ctx = self._valid_context()
        ctx.macro = _macro(kill_switch=True)
        passed, results = gate.run_all(_buy(), ctx)
        assert not passed
        # Checks 0-5 ran (6 checks total, short-circuit)
        assert len(results) == 6
        assert not results[-1].passed
        assert results[-1].check_name == "macro_kill_switch"

    def test_short_circuit_on_kill_switch_soft_halt(self):
        gate = PreTradeRiskGate(enforce_market_hours=True)
        ctx = self._valid_context()
        ctx.halt_state = HaltState.SOFT_HALT
        ctx.halt_reason = "operator soft halt"
        passed, results = gate.run_all(_buy(), ctx)
        assert not passed
        # Short-circuit on Check #0
        assert len(results) == 1
        assert not results[0].passed
        assert results[0].check_name == "kill_switch_halt"

    def test_rate_limit_not_charged_on_blocked_order(self):
        """Rate counter must only increment on full-pass — blocked orders waste no budget."""
        gate = PreTradeRiskGate(max_order_rate_per_min=2, enforce_market_hours=True)
        ctx = self._valid_context()
        # Block at macro kill switch
        ctx.macro = _macro(kill_switch=True)
        for _ in range(10):
            gate.run_all(_buy(), ctx)
        # Now allow the order through; rate counter should still be 0
        valid_ctx = self._valid_context()
        valid_ctx.timestamp = _rth_timestamp()
        passed, results = gate.run_all(_buy(), valid_ctx)
        assert passed  # Would fail if rate was charged for blocked orders

    # -- run_all(skip=...) ---------------------------------------------------

    def _hot_context(self) -> RiskContext:
        """Valid context except portfolio heat (7%) is over a 6% cap."""
        ctx = self._valid_context()
        ctx.open_positions = [_position("MSFT", unrealized_pl=-7_000.0)]
        return ctx

    def test_skip_portfolio_heat_passes_and_does_not_run_it(self):
        gate = PreTradeRiskGate(max_portfolio_heat=0.06, enforce_market_hours=True)
        passed, results = gate.run_all(_buy(), self._hot_context(), skip={"portfolio_heat"})
        assert passed
        assert "portfolio_heat" not in [r.check_name for r in results]
        assert len(results) == 10

    def test_default_run_all_still_blocks_on_heat(self):
        gate = PreTradeRiskGate(max_portfolio_heat=0.06, enforce_market_hours=True)
        passed, results = gate.run_all(_buy(), self._hot_context())
        assert not passed
        assert results[-1].check_name == "portfolio_heat"

    def test_unknown_skip_name_raises(self):
        gate = PreTradeRiskGate(enforce_market_hours=True)
        with pytest.raises(ValueError):
            gate.run_all(_buy(), self._valid_context(), skip={"not_a_check"})

    def test_run_order_unchanged(self):
        gate = PreTradeRiskGate(enforce_market_hours=True)
        passed, results = gate.run_all(_buy(), self._valid_context())
        assert passed
        assert results[0].check_name == "kill_switch_halt"
        assert results[-1].check_name == "max_order_rate"

    def test_skipping_all_account_level_checks_keeps_the_rest(self):
        gate = PreTradeRiskGate(max_portfolio_heat=0.06, enforce_market_hours=True)
        passed, results = gate.run_all(_buy(), self._hot_context(), skip=ACCOUNT_LEVEL_CHECKS)
        assert passed
        names = {r.check_name for r in results}
        assert not names & ACCOUNT_LEVEL_CHECKS
        assert {"kill_switch_halt", "macro_kill_switch", "max_order_rate"} <= names


# ---------------------------------------------------------------------------
# Risk-increasing orders: sleeve shorts (fix-sleeve-short-risk-gate, 2026-11-23)
# ---------------------------------------------------------------------------

_SLEEVE = "macd-trend/MACD_LongShort"


def _short_open(qty: float = 2.0) -> OrderIntent:
    """A forward-test sleeve opening / growing a short."""
    intent = _sell("SPY", qty, _SLEEVE)
    intent.allow_short = True
    return intent


def _short_position(qty: float = -2.0, strategy: str = _SLEEVE) -> PositionSnapshot:
    return PositionSnapshot(symbol="SPY", qty=qty, avg_entry_price=500.0,
                            market_value=qty * 500.0, unrealized_pl=0.0,
                            strategy_id=strategy)


def _cover_ctx(**kw) -> RiskContext:
    return RiskContext(open_positions=[_short_position()], **kw)


class TestIncreasesRisk:
    def test_rule(self):
        from execution.risk_gate import _increases_risk

        ctx = _cover_ctx()
        assert _increases_risk(_short_open(), ctx) is True
        assert _increases_risk(_sell("SPY", 2.0, _SLEEVE), ctx) is False   # plain SELL
        assert _increases_risk(_buy("SPY", 2.0, _SLEEVE), ctx) is False    # full cover
        assert _increases_risk(_buy("SPY", 1.0, _SLEEVE), ctx) is False    # partial cover
        assert _increases_risk(_buy("SPY", 3.0, _SLEEVE), ctx) is True     # flip into a long
        assert _increases_risk(_buy("SPY", 2.0, "other"), ctx) is True     # someone else's short
        assert _increases_risk(_buy("QQQ", 2.0, _SLEEVE), ctx) is True     # other symbol
        assert _increases_risk(_buy("SPY", 2.0, _SLEEVE), RiskContext()) is True
        long_ctx = RiskContext(open_positions=[_short_position(qty=+2.0)])
        assert _increases_risk(_buy("SPY", 1.0, _SLEEVE), long_ctx) is True


class TestShortOpenAndCoverAreJudgedByRisk:
    """Kill switch / soft halt / daily loss: a short-open is blocked like a new
    long, its buy-to-cover passes like a long's exit."""

    def test_macro_kill_switch(self, monkeypatch):
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True)
        gate = PreTradeRiskGate()
        ctx = _cover_ctx(macro=_macro(kill_switch=True, data_unavailable=True))
        assert not gate.macro_kill_switch_check(_short_open(), ctx).passed
        assert gate.macro_kill_switch_check(_buy("SPY", 2.0, _SLEEVE), ctx).passed

    def test_soft_halt(self):
        gate = PreTradeRiskGate(side_effects=False)
        ctx = _cover_ctx(halt_state=HaltState.SOFT_HALT, halt_reason="test")
        blocked = gate.kill_switch_halt_check(_short_open(), ctx)
        assert not blocked.passed and "risk-increasing SELL" in blocked.reason
        assert gate.kill_switch_halt_check(_buy("SPY", 2.0, _SLEEVE), ctx).passed

    def test_daily_loss_breach_and_unmeasured(self):
        gate = PreTradeRiskGate(daily_loss_limit_pct=0.02)
        breached = _cover_ctx(account=_account(95_000.0), start_of_day_equity=100_000.0)
        assert not gate.daily_loss_limit_check(_short_open(), breached).passed
        assert gate.daily_loss_limit_check(_buy("SPY", 2.0, _SLEEVE), breached).passed
        unmeasured = _cover_ctx(account=_account(), start_of_day_equity=None)
        assert not gate.daily_loss_limit_check(_short_open(), unmeasured).passed
        assert gate.daily_loss_limit_check(_buy("SPY", 2.0, _SLEEVE), unmeasured).passed

    def test_hmm_heat_size_and_validation(self):
        gate = PreTradeRiskGate(max_position_size_pct=0.01, max_portfolio_heat=0.01)
        losing = PositionSnapshot(symbol="SPY", qty=-2.0, avg_entry_price=500.0,
                                  market_value=-1000.0, unrealized_pl=-5_000.0,
                                  strategy_id=_SLEEVE)
        ctx = RiskContext(
            open_positions=[losing], account=_account(100_000.0),
            current_prices={"SPY": 500_000.0},
            macro=_macro(hmm_risk_on_probability=0.05),
            validation_reports={_SLEEVE: False},
        )
        for check in ("hmm_regime_check", "portfolio_heat_check",
                      "max_position_size_check", "minimum_validation_check"):
            fn = getattr(gate, check)
            assert not fn(_short_open(), ctx).passed, check
            assert fn(_buy("SPY", 2.0, _SLEEVE), ctx).passed, check

    def test_run_all_kill_switch_traps_nothing(self, monkeypatch):
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True)
        gate = PreTradeRiskGate(enforce_market_hours=False, side_effects=False,
                                max_order_rate_per_min=100)
        ctx = _cover_ctx(macro=_macro(kill_switch=True, data_unavailable=True),
                         account=_account(), start_of_day_equity=100_000.0,
                         halt_state=HaltState.NORMAL)
        ok, results = gate.run_all(_short_open(), ctx)
        assert not ok and results[-1].check_name == "macro_kill_switch"
        ok, _ = gate.run_all(_buy("SPY", 2.0, _SLEEVE), ctx)
        assert ok


class TestLongOnlyVerdictsUnchanged:
    """main_pipeline is long-only: every check gives the same verdict as the
    old ``side == BUY`` rule for plain BUYs and SELLs."""

    @pytest.mark.parametrize("macro_kwargs", [
        dict(kill_switch=True), dict(hmm_risk_on_probability=0.05), dict(),
    ])
    @pytest.mark.parametrize("halt", [HaltState.NORMAL, HaltState.SOFT_HALT])
    @pytest.mark.parametrize("sod", [None, 100_000.0, 200_000.0])
    def test_plain_buy_and_sell(self, monkeypatch, macro_kwargs, halt, sod):
        monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True)
        gate = PreTradeRiskGate(max_position_size_pct=0.01, max_portfolio_heat=0.01,
                                side_effects=False)
        ctx = RiskContext(
            macro=_macro(**macro_kwargs),
            open_positions=[_position("AAPL", qty=5.0, unrealized_pl=-5_000.0)],
            account=_account(100_000.0), current_prices={"AAPL": 50_000.0},
            start_of_day_equity=sod, validation_reports={"main_pipeline": False},
            halt_state=halt,
        )
        buy, sell = _buy("AAPL", 1.0, "main_pipeline"), _sell("AAPL", 1.0, "main_pipeline")
        for check in ("kill_switch_halt_check", "max_position_size_check",
                      "portfolio_heat_check", "daily_loss_limit_check",
                      "macro_kill_switch_check", "hmm_regime_check",
                      "minimum_validation_check"):
            fn = getattr(gate, check)
            # A SELL (long exit) always passes, as before.
            assert fn(sell, ctx).passed, check
        # The BUY is judged: with this context every judged check blocks it
        # unless its own trigger is absent.
        assert not gate.max_position_size_check(buy, ctx).passed
        assert not gate.portfolio_heat_check(buy, ctx).passed
        assert not gate.minimum_validation_check(buy, ctx).passed
        assert gate.kill_switch_halt_check(buy, ctx).passed is (halt == HaltState.NORMAL)
        assert gate.daily_loss_limit_check(buy, ctx).passed is (sod == 100_000.0)
        assert gate.macro_kill_switch_check(buy, ctx).passed is (not macro_kwargs.get("kill_switch"))
        assert gate.hmm_regime_check(buy, ctx).passed is ("hmm_risk_on_probability" not in macro_kwargs)


@pytest.mark.parametrize("redact", [False, True])
def test_redact_reasons_keeps_only_the_check_name(monkeypatch, tmp_path, caplog, redact):
    """The agent paper test (study A1) is blinded: a refusal must not show an
    arm's P&L in the log, the block log, an alert or the returned reason."""
    import observability.alerts as alerts

    sent = []
    monkeypatch.setattr(alerts, "send_alert", lambda *a, **k: sent.append(a))
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path)
    gate = PreTradeRiskGate(max_portfolio_heat=0.06, enforce_market_hours=False, redact_reasons=redact)
    ctx = RiskContext(account=_account(100_000.0), open_positions=[_position("ZZZ", 1.0, -12_345.0)],
                      current_prices={"AAPL": 100.0}, start_of_day_equity=100_000.0)
    ok, results = gate.run_all(_buy(qty=1.0), ctx, skip={"macro_kill_switch"})
    assert not ok and results[-1].check_name == "portfolio_heat"
    text = caplog.text + (tmp_path / "risk_gate_blocks.jsonl").read_text() + results[-1].reason + str(sent)
    assert ("12.3" in text) is not redact and bool(sent) is not redact
    assert "portfolio_heat" in text
