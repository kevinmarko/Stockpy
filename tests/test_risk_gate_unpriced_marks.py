"""PreTradeRiskGate with unpriced paper marks (execution/unpriced_marks.py).

2026-11-30: every main_pipeline paper BUY was blocked all day because a few
illiquid holdings (~0.3% of a ~$995k account) had no live quote. The size and
heat checks now write such holdings down to $0 while they are measurable,
long and at most RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION of the ledger's
equity; above it (or short / unmeasurable / no equity) they still fail closed.
Contexts with nothing unpriced are judged exactly as before
(``TestFullyPricedIsByteIdentical``). See
docs/known_issues/unpriced_marks_froze_paper_buys_2026_11.md.
"""

from __future__ import annotations

import dataclasses
import itertools
import math
from datetime import datetime, timezone

import pytest

from execution.broker_base import AccountSnapshot, OrderIntent, OrderSide, OrderType, PositionSnapshot
from execution.risk_gate import PreTradeRiskGate, RiskContext

LIMIT = 0.005
NOON_UTC = datetime(2026, 11, 30, 17, 0, tzinfo=timezone.utc)  # 12:00 ET, Monday


def _buy(symbol="AAPL", qty=1.0, strategy="main_pipeline"):
    return OrderIntent(strategy_id=strategy, symbol=symbol, side=OrderSide.BUY, qty=qty,
                       order_type=OrderType.MARKET)


def _sell(symbol="AAPL", qty=1.0, strategy="main_pipeline"):
    return OrderIntent(strategy_id=strategy, symbol=symbol, side=OrderSide.SELL, qty=qty,
                       order_type=OrderType.MARKET)


def _acct(equity=100_000.0, **kw):
    return AccountSnapshot(equity=equity, cash=equity / 2, buying_power=equity / 2, **kw)


def _pos(symbol, qty=10.0, avg=100.0, upl=0.0, est=False, sid="main_pipeline"):
    return PositionSnapshot(symbol=symbol, qty=qty, avg_entry_price=avg,
                            market_value=qty * avg + upl, unrealized_pl=upl,
                            strategy_id=sid, mark_is_estimated=est)


def _unpriced(symbol, value, sid="main_pipeline"):
    """A long position worth ``value`` at cost, no live quote."""
    return _pos(symbol, qty=value / 10.0, avg=10.0, est=True, sid=sid)


def _gate(**kw):
    kw.setdefault("max_unpriced_equity_fraction", LIMIT)
    return PreTradeRiskGate(**kw)


# ---------------------------------------------------------------------------
# The 2026-11-30 book: ~0.3% unpriced
# ---------------------------------------------------------------------------


class TestSmallUnpricedBookWritesDown:
    def _ctx(self, **kw):
        base = dict(
            open_positions=[_pos("MSFT", upl=-500.0), _unpriced("FUNR", 2_000.0), _unpriced("CRAC", 1_000.0)],
            account=_acct(1_000_000.0),
            current_prices={"AAPL": 100.0},
            start_of_day_equity=1_000_000.0,
        )
        base.update(kw)
        return RiskContext(**base)

    def test_position_size_passes_against_e_minus_u(self):
        r = _gate(max_position_size_pct=0.1).max_position_size_check(_buy(qty=10), self._ctx())
        assert r.passed
        assert "sized against $997,000 priced equity" in r.reason
        assert "$3,000 unpriced" in r.reason and "CRAC, FUNR" in r.reason

    def test_notional_that_fits_e_but_not_e_minus_u_is_blocked(self):
        # limit 10% of E = $100,000; of E - U = $99,700. Notional $99,800.
        r = _gate(max_position_size_pct=0.1).max_position_size_check(_buy(qty=998), self._ctx())
        assert not r.passed
        assert "notional $99,800 > max $99,700" in r.reason
        assert "of $997,000 equity after valuing $3,000 unpriced" in r.reason
        # Without the unpriced names the same order passes.
        ctx = self._ctx(open_positions=[_pos("MSFT", upl=-500.0)])
        assert _gate(max_position_size_pct=0.1).max_position_size_check(_buy(qty=998), ctx).passed

    def test_heat_counts_the_unpriced_cost_as_lost(self):
        # (500 measured + 3,000 unpriced) / 997,000 = 0.351%
        r = _gate(max_portfolio_heat=0.06).portfolio_heat_check(_buy(), self._ctx())
        assert r.passed and r.reason.startswith("heat 0.35% ≤ 6.00%")
        assert "$3,000 unpriced cost counted as lost" in r.reason
        # A heat limit between "measured only" (0.05%) and "with the unpriced cost" blocks.
        blocked = _gate(max_portfolio_heat=0.003).portfolio_heat_check(_buy(), self._ctx())
        assert not blocked.passed and "portfolio heat 0.35% > limit 0.30%" in blocked.reason

    def test_daily_loss_uses_e_minus_u(self):
        r = _gate(daily_loss_limit_pct=0.02).daily_loss_limit_check(_buy(), self._ctx())
        assert r.passed and "intraday P&L -0.30%" in r.reason
        # SOD 1,000,000, E = 1,000,000, U = 3,000; a 0.25% limit is breached by U alone.
        blocked = _gate(daily_loss_limit_pct=0.0025).daily_loss_limit_check(_buy(), self._ctx())
        assert not blocked.passed and "intraday P&L -0.30% < limit -0.25%" in blocked.reason

    def test_run_all_approves_the_buy(self):
        ctx = self._ctx(halt_state="NORMAL", timestamp=NOON_UTC)
        ok, results = _gate(enforce_market_hours=False, side_effects=False).run_all(_buy(qty=10), ctx)
        assert ok, [(r.check_name, r.reason) for r in results]

    def test_run_all_blocks_at_three_percent(self):
        ctx = self._ctx(halt_state="NORMAL", timestamp=NOON_UTC,
                        open_positions=[_pos("MSFT"), _unpriced("FUNR", 30_000.0)])
        ok, results = _gate(enforce_market_hours=False, side_effects=False).run_all(_buy(qty=10), ctx)
        assert not ok
        assert results[-1].check_name == "max_position_size"
        assert "3.00%" in results[-1].reason and "limit 0.50%" in results[-1].reason

    def test_sells_pass_whatever_is_unpriced(self):
        ctx = self._ctx(open_positions=[_unpriced("FUNR", 900_000.0), _pos("X", qty=-1, est=True)])
        g = _gate()
        for check in (g.max_position_size_check, g.portfolio_heat_check, g.daily_loss_limit_check):
            assert check(_sell(), ctx).passed


# ---------------------------------------------------------------------------
# Threshold boundary and fail-closed cases
# ---------------------------------------------------------------------------


class TestThresholdAndFailClosed:
    CHECKS = ("max_position_size_check", "portfolio_heat_check", "daily_loss_limit_check")

    def _ctx(self, positions, account=None, sod=100_000.0):
        return RiskContext(open_positions=positions, account=account or _acct(),
                           current_prices={"AAPL": 100.0}, start_of_day_equity=sod)

    @pytest.mark.parametrize("check", CHECKS)
    @pytest.mark.parametrize("value,passes", [(499.0, True), (500.0, True), (501.0, False)])
    def test_boundary_equal_passes_over_blocks(self, check, value, passes):
        r = getattr(_gate(max_portfolio_heat=0.06, daily_loss_limit_pct=0.02), check)(
            _buy(), self._ctx([_unpriced("ZZZ", value)]))
        assert r.passed is passes, r.reason
        if not passes:
            assert "ZZZ" in r.reason and "no live mark" in r.reason and "failing closed" in r.reason

    @pytest.mark.parametrize("check", CHECKS)
    def test_unpriced_short_blocks(self, check):
        r = getattr(_gate(), check)(_buy(), self._ctx([_pos("SPY", qty=-0.1, avg=500.0, est=True)]))
        assert not r.passed and "SHORT" in r.reason

    @pytest.mark.parametrize("check", CHECKS)
    def test_ledger_level_short_blocks_even_outside_the_context(self, check):
        acct = _acct(mark_is_estimated=True, unpriced_value=50.0, unpriced_symbols=("SPY",),
                     unpriced_has_short=True)
        r = getattr(_gate(), check)(_buy(), self._ctx([_pos("MSFT")], account=acct))
        assert not r.passed and "SHORT" in r.reason

    @pytest.mark.parametrize("check", CHECKS)
    def test_account_flagged_without_value_blocks(self, check):
        acct = _acct(mark_is_estimated=True, unpriced_symbols=("ZZZ",))  # unpriced_value None
        r = getattr(_gate(), check)(_buy(), self._ctx([_pos("MSFT")], account=acct))
        assert not r.passed and "cannot be measured" in r.reason

    @pytest.mark.parametrize("check", CHECKS)
    @pytest.mark.parametrize("bad", [float("nan"), float("inf")])
    def test_non_finite_unpriced_value_blocks(self, check, bad):
        acct = _acct(mark_is_estimated=True, unpriced_value=bad, unpriced_symbols=("ZZZ",))
        r = getattr(_gate(), check)(_buy(), self._ctx([_pos("MSFT")], account=acct))
        assert not r.passed

    @pytest.mark.parametrize("check", ("max_position_size_check", "portfolio_heat_check"))
    @pytest.mark.parametrize("equity", [0.0, -5.0, float("nan")])
    def test_bad_equity_with_anything_unpriced_blocks_before_the_skip_branch(self, check, equity):
        # Fully priced, equity <= 0 is "no account snapshot — skipping" (a pass);
        # with an unpriced mark it must fail closed (amendment 7).
        r = getattr(_gate(), check)(_buy(), self._ctx([_unpriced("ZZZ", 10.0)], account=_acct(equity)))
        assert not r.passed and "failing closed" in r.reason

    def test_no_account_with_unpriced_blocks_size(self):
        ctx = RiskContext(open_positions=[_unpriced("ZZZ", 10.0)], current_prices={"AAPL": 100.0})
        assert not _gate().max_position_size_check(_buy(), ctx).passed
        assert not _gate().portfolio_heat_check(_buy(), ctx).passed

    def test_unreadable_row_counts_as_unmeasurable(self):
        class _Bad:
            symbol = "ZZZ"
            qty = 1.0
            avg_entry_price = 1.0
            unrealized_pl = 0.0
            strategy_id = "main_pipeline"

            @property
            def mark_is_estimated(self):
                raise RuntimeError("unreadable")

        r = _gate().max_position_size_check(_buy(), self._ctx([_Bad()]))
        assert not r.passed and "cannot be measured" in r.reason

    def test_old_account_shape_takes_the_value_from_positions(self):
        # AccountSnapshot without the new fields (defaults) + flagged positions.
        ok = _gate().max_position_size_check(_buy(), self._ctx([_unpriced("ZZZ", 300.0)]))
        assert ok.passed and "$300 unpriced" in ok.reason
        over = _gate().max_position_size_check(_buy(), self._ctx([_unpriced("ZZZ", 600.0)]))
        assert not over.passed

    def test_account_and_positions_flag_different_symbols(self):
        """The orchestrator marks the account and its positions in two reads:
        the account (whole ledger) says FUNR, the main_pipeline context says
        STLY. U = max(account 400, context 250) for E - U; the heat numerator
        adds only the context's 250."""
        acct = _acct(mark_is_estimated=True, unpriced_value=400.0, unpriced_symbols=("FUNR",))
        ctx = self._ctx([_unpriced("STLY", 250.0), _pos("MSFT", upl=-100.0)], account=acct)
        heat = _gate(max_portfolio_heat=0.06).portfolio_heat_check(_buy(), ctx)
        # (100 + 250) / (100,000 - 400)
        assert heat.passed and f"heat {350 / 99_600 * 100:.2f}%" in heat.reason
        assert "FUNR, STLY" in heat.reason
        size = _gate(max_position_size_pct=0.5).max_position_size_check(_buy(), ctx)
        assert "$99,600 priced equity" in size.reason

    def test_sleeve_context_sees_ledger_level_unpriced(self):
        """A sleeve context holds only its own positions, but the account is
        the whole ledger: main_pipeline's unpriced holding counts (stricter
        for sleeves, PR "Defaults changed")."""
        acct = _acct(mark_is_estimated=True, unpriced_value=800.0, unpriced_symbols=("FUNR",))
        ctx = self._ctx([_pos("SPY", sid="module/momentum")], account=acct)
        r = _gate().max_position_size_check(_buy(strategy="module/momentum"), ctx)
        assert not r.passed and "0.80%" in r.reason

    def test_limit_from_settings_by_default(self, monkeypatch):
        from settings import settings

        monkeypatch.setattr(settings, "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", 0.01)
        ctx = self._ctx([_unpriced("ZZZ", 800.0)])
        assert PreTradeRiskGate().max_position_size_check(_buy(), ctx).passed
        monkeypatch.setattr(settings, "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", 0.005)
        assert not PreTradeRiskGate().max_position_size_check(_buy(), ctx).passed

    def test_settings_default_is_half_a_percent(self):
        from settings import Settings

        assert Settings.model_fields["RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION"].default == 0.005

    @pytest.mark.parametrize("bad", [float("nan"), -0.1, 1.5])
    def test_setting_rejects_unusable_values(self, bad):
        from pydantic import ValidationError

        from settings import settings

        with pytest.raises(ValidationError):
            settings.model_copy().__class__.__pydantic_validator__.validate_assignment(
                settings.model_copy(), "RISK_GATE_MAX_UNPRICED_EQUITY_FRACTION", bad)


# ---------------------------------------------------------------------------
# Fully priced contexts: byte-identical to the old gate
# ---------------------------------------------------------------------------


def _old_size(gate, intent, ctx):
    """origin/main's max_position_size_check body for a context with no
    estimated marks (the only branch it shares with the new code)."""
    if ctx.account is None:
        return True, "no account snapshot — skipping"
    equity = ctx.account.equity
    if not (isinstance(equity, (int, float)) and math.isfinite(equity)):
        return False, None
    if equity <= 0:
        return True, "no account snapshot — skipping"
    price = ctx.current_prices.get(intent.symbol.upper())
    if price is None:
        return True, "no market price — skipping"
    notional = intent.qty * price
    max_notional = gate.max_position_size_pct * equity
    if notional > max_notional:
        return False, (f"{intent.symbol} notional ${notional:,.0f} > max ${max_notional:,.0f} "
                       f"({gate.max_position_size_pct*100:.0f}% of ${ctx.account.equity:,.0f} equity)")
    return True, f"notional ${notional:,.0f} ≤ ${max_notional:,.0f}"


def _old_heat(gate, ctx):
    if not ctx.open_positions:
        return True, "no open positions — heat = 0%"
    if ctx.account is None or ctx.account.equity <= 0:
        return True, "no account snapshot — skipping"
    adverse = sum(abs(p.unrealized_pl) for p in ctx.open_positions if p.unrealized_pl < 0)
    heat = adverse / ctx.account.equity
    if heat > gate.max_portfolio_heat:
        return False, (f"portfolio heat {heat*100:.2f}% > limit {gate.max_portfolio_heat*100:.2f}% — "
                       "halting new long exposure")
    return True, f"heat {heat*100:.2f}% ≤ {gate.max_portfolio_heat*100:.2f}%"


def _old_loss(gate, ctx):
    pnl = (ctx.account.equity - ctx.start_of_day_equity) / ctx.start_of_day_equity
    if pnl < -gate.daily_loss_limit_pct:
        return False, (f"intraday P&L {pnl*100:.2f}% < limit -{gate.daily_loss_limit_pct*100:.2f}% — "
                       "halting new orders")
    return True, f"intraday P&L {pnl*100:.2f}% ≥ -{gate.daily_loss_limit_pct*100:.2f}%"


_GRID = list(itertools.product(
    [None, 0.0, 50_000.0, 1_000_000.0],          # equity (None = no account)
    [[], [_pos("MSFT", upl=-700.0)], [_pos("MSFT", upl=-9_000.0), _pos("KO", upl=300.0)]],
    [0.5, 50.0, 5_000.0],                          # order qty at $100
    [None, 0.0],                                   # account.unpriced_value: not reported / the paper store's 0
))


@pytest.mark.parametrize("equity,positions,qty,reported", _GRID)
def test_fully_priced_is_byte_identical(equity, positions, qty, reported):
    acct = None
    if equity is not None:
        acct = _acct(equity)
        if reported == 0.0:
            acct = dataclasses.replace(acct, unpriced_value=0.0)  # the paper store, nothing unpriced
    ctx = RiskContext(open_positions=list(positions), account=acct,
                      current_prices={"AAPL": 100.0}, start_of_day_equity=60_000.0)
    gate = _gate(max_position_size_pct=0.2, max_portfolio_heat=0.06, daily_loss_limit_pct=0.02)
    intent = _buy(qty=qty)
    r = gate.max_position_size_check(intent, ctx)
    assert (r.passed, r.reason) == _old_size(gate, intent, ctx)
    h = gate.portfolio_heat_check(intent, ctx)
    assert (h.passed, h.reason) == _old_heat(gate, ctx)
    if acct is not None:
        d = gate.daily_loss_limit_check(intent, ctx)
        assert (d.passed, d.reason) == _old_loss(gate, ctx)


# ---------------------------------------------------------------------------
# The Robinhood queue and flatten proposals never carry unpriced fields
# ---------------------------------------------------------------------------


class TestRealMoneyContextsCarryNoUnpricedFields:
    def test_queue_builder_context(self):
        from types import SimpleNamespace

        from execution import queue_builder

        snapshot = SimpleNamespace(
            total_equity=50_000.0, buying_power=10_000.0,
            positions={"AAPL": SimpleNamespace(symbol="AAPL", quantity=3.0, current_price=0.0,
                                               average_cost=150.0, market_value=0.0,
                                               unrealized_pl=0.0)},
        )
        ctx = queue_builder._build_risk_context(snapshot, now=NOON_UTC)
        a = ctx.account
        assert a.mark_is_estimated is False and a.unpriced_value is None
        assert a.unpriced_symbols == () and a.unpriced_has_short is False
        assert not any(p.mark_is_estimated for p in ctx.open_positions)
        from execution.unpriced_marks import unpriced_exposure

        assert unpriced_exposure(ctx.account, ctx.open_positions).any is False

    def test_flatten_proposal_context(self):
        from execution import flatten_proposal
        from execution.unpriced_marks import unpriced_exposure

        views = [{"symbol": "AAPL", "qty": 3.0, "avg": 150.0, "market_value": 0.0,
                  "unrealized_pl": 0.0, "price": 0.0}]
        ctx = flatten_proposal._build_risk_context(views, now=NOON_UTC)
        a = ctx.account
        assert a.mark_is_estimated is False and a.unpriced_value is None
        assert a.unpriced_symbols == () and a.unpriced_has_short is False
        assert not any(p.mark_is_estimated for p in ctx.open_positions)
        assert unpriced_exposure(ctx.account, ctx.open_positions).any is False

    def test_no_robinhood_source_sets_the_fields(self):
        """Only the paper store fills them: no execution/data module that
        builds a Robinhood/Agentic context mentions them."""
        from pathlib import Path

        root = Path(__file__).resolve().parents[1]
        for rel in ("execution/queue_builder.py", "execution/flatten_proposal.py",
                    "execution/agentic_preflight.py", "data/robinhood_portfolio.py"):
            text = (root / rel).read_text(encoding="utf-8")
            for field in ("mark_is_estimated", "unpriced_value", "unpriced_symbols", "unpriced_has_short"):
                assert field not in text, (rel, field)
