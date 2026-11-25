"""PreTradeRiskGate fails closed on non-finite inputs (2026-11-25).

Every comparison with NaN is False, so before this fix a NaN account equity,
price or order quantity slipped past the ``<= 0`` guards and then passed
``notional > max_notional``; a NaN unrealized P&L dropped out of the heat sum;
and a NaN HMM probability was reported as "risk-off=nan <= threshold".
See docs/known_issues/risk_gate_nonfinite_inputs_pass_2026_11.md.

Pinned here:
* max_position_size / portfolio_heat block a risk-increasing BUY on a
  non-finite input, and still let a risk-reducing SELL through;
* the existing "no data -> skip" policy (None account, None price) is unchanged;
* finite inputs give the same verdicts as before;
* a NaN HMM probability is treated like a missing one (operator decision):
  the check passes, with an honest "unmeasured" reason, in both gate modes.
"""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from dto_models import MacroEconomicDTO
from execution.broker_base import (
    AccountSnapshot,
    OrderIntent,
    OrderSide,
    OrderType,
    PositionSnapshot,
)
from execution.risk_gate import PreTradeRiskGate, RiskContext

NONFINITE = [float("nan"), float("inf"), float("-inf")]


def _intent(side: OrderSide, qty: float = 5.0, symbol: str = "AAPL") -> OrderIntent:
    return OrderIntent(strategy_id="test", symbol=symbol, side=side, qty=qty,
                       order_type=OrderType.MARKET)


def _account(equity: float = 100_000.0) -> AccountSnapshot:
    return AccountSnapshot(equity=equity, cash=50_000.0, buying_power=50_000.0)


def _held(symbol: str = "AAPL", unrealized_pl: float = 0.0) -> PositionSnapshot:
    return PositionSnapshot(symbol=symbol, qty=10.0, avg_entry_price=100.0,
                            market_value=1_000.0, unrealized_pl=unrealized_pl)


def _gate() -> PreTradeRiskGate:
    return PreTradeRiskGate(max_position_size_pct=0.10, max_portfolio_heat=0.06)


class TestMaxPositionSize:
    @pytest.mark.parametrize("equity", NONFINITE)
    def test_nonfinite_equity_blocks_buy(self, equity):
        ctx = RiskContext(account=_account(equity), current_prices={"AAPL": 150.0})
        r = _gate().max_position_size_check(_intent(OrderSide.BUY), ctx)
        assert r.passed is False and "equity" in r.reason

    @pytest.mark.parametrize("price", NONFINITE)
    def test_nonfinite_price_blocks_buy(self, price):
        ctx = RiskContext(account=_account(), current_prices={"AAPL": price})
        r = _gate().max_position_size_check(_intent(OrderSide.BUY), ctx)
        assert r.passed is False and "price" in r.reason

    @pytest.mark.parametrize("qty", NONFINITE)
    def test_nonfinite_qty_blocks_buy(self, qty):
        ctx = RiskContext(account=_account(), current_prices={"AAPL": 150.0})
        r = _gate().max_position_size_check(_intent(OrderSide.BUY, qty=qty), ctx)
        assert r.passed is False and "quantity" in r.reason

    def test_the_billion_share_probe_now_blocks(self):
        # The execution sweep's probe: NaN equity let a 1e9-share BUY pass.
        ctx = RiskContext(account=_account(float("nan")), current_prices={"AAPL": 150.0})
        r = _gate().max_position_size_check(_intent(OrderSide.BUY, qty=1e9), ctx)
        assert r.passed is False

    def test_nonfinite_limit_blocks_buy(self):
        gate = PreTradeRiskGate(max_position_size_pct=float("nan"))
        ctx = RiskContext(account=_account(), current_prices={"AAPL": 150.0})
        assert gate.max_position_size_check(_intent(OrderSide.BUY), ctx).passed is False

    @pytest.mark.parametrize("equity", NONFINITE)
    def test_sell_of_held_position_still_passes(self, equity):
        ctx = RiskContext(account=_account(equity), current_prices={"AAPL": 150.0},
                          open_positions=[_held()])
        r = _gate().max_position_size_check(_intent(OrderSide.SELL), ctx)
        assert r.passed is True

    def test_no_data_policy_unchanged(self):
        # None account / None price still skip (pass), as before.
        assert _gate().max_position_size_check(_intent(OrderSide.BUY), RiskContext()).passed is True
        ctx = RiskContext(account=_account(), current_prices={})
        assert _gate().max_position_size_check(_intent(OrderSide.BUY), ctx).passed is True

    def test_finite_inputs_unchanged(self):
        ctx = RiskContext(account=_account(), current_prices={"AAPL": 150.0})
        ok = _gate().max_position_size_check(_intent(OrderSide.BUY, qty=5), ctx)     # $750 <= $10k
        big = _gate().max_position_size_check(_intent(OrderSide.BUY, qty=100), ctx)  # $15k > $10k
        assert ok.passed is True and big.passed is False


class TestPortfolioHeat:
    @pytest.mark.parametrize("equity", NONFINITE)
    def test_nonfinite_equity_blocks_buy(self, equity):
        ctx = RiskContext(account=_account(equity), open_positions=[_held("MSFT", -10.0)])
        r = _gate().portfolio_heat_check(_intent(OrderSide.BUY), ctx)
        assert r.passed is False and "equity" in r.reason

    @pytest.mark.parametrize("pl", NONFINITE)
    def test_nonfinite_unrealized_pl_blocks_buy(self, pl):
        ctx = RiskContext(account=_account(),
                          open_positions=[_held("MSFT", pl), _held("NVDA", -10.0)])
        r = _gate().portfolio_heat_check(_intent(OrderSide.BUY), ctx)
        assert r.passed is False and "MSFT" in r.reason and "NVDA" not in r.reason

    def test_nonfinite_heat_limit_blocks_buy(self):
        gate = PreTradeRiskGate(max_position_size_pct=0.10, max_portfolio_heat=float("nan"))
        ctx = RiskContext(account=_account(), open_positions=[_held("MSFT", -10.0)])
        assert gate.portfolio_heat_check(_intent(OrderSide.BUY), ctx).passed is False

    def test_sell_still_passes(self):
        ctx = RiskContext(account=_account(float("nan")),
                          open_positions=[_held("AAPL", float("nan"))])
        assert _gate().portfolio_heat_check(_intent(OrderSide.SELL), ctx).passed is True

    def test_finite_inputs_unchanged(self):
        cool = RiskContext(account=_account(), open_positions=[_held("MSFT", -1_000.0)])  # 1%
        hot = RiskContext(account=_account(), open_positions=[_held("MSFT", -10_000.0)])  # 10%
        assert _gate().portfolio_heat_check(_intent(OrderSide.BUY), cool).passed is True
        assert _gate().portfolio_heat_check(_intent(OrderSide.BUY), hot).passed is False


def _macro(p):
    m = MagicMock(spec=MacroEconomicDTO)
    m.killSwitch = False
    m.vix = 15.0
    m.market_regime = "RISK ON"
    m.hmm_risk_on_probability = p
    m.data_unavailable = False
    return m


class TestHmmRegime:
    @pytest.mark.parametrize("mode", ["block", "size_down"])
    @pytest.mark.parametrize("p", NONFINITE)
    def test_unmeasured_probability_skips_with_honest_reason(self, monkeypatch, mode, p):
        from settings import settings
        monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", mode)
        r = _gate().hmm_regime_check(_intent(OrderSide.BUY), RiskContext(macro=_macro(p)))
        assert r.passed is True
        assert "unmeasured" in r.reason and "risk-off=" not in r.reason

    def test_finite_block_mode_unchanged(self, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "block")
        gate = _gate()
        assert gate.hmm_regime_check(_intent(OrderSide.BUY), RiskContext(macro=_macro(0.70))).passed is True
        assert gate.hmm_regime_check(_intent(OrderSide.BUY), RiskContext(macro=_macro(0.05))).passed is False
