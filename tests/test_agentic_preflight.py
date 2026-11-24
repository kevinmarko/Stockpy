"""Tests for execution/agentic_preflight.py — Agent 3 (Portfolio & Risk Manager).

Fully offline. MCP payloads below copy the real response shapes observed on
2026-11-03 (get_portfolio, get_equity_positions, get_equity_quotes,
get_trade_approvals), with made-up numbers.
"""

from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest
from hypothesis import example, given, settings as hsettings, strategies as st

from execution import agentic_preflight as ap
from execution.receipts_store import make_dedup_key

NOW = datetime(2026, 11, 3, 15, 0, tzinfo=timezone.utc)


# ---------------------------------------------------------------------------
# Builders
# ---------------------------------------------------------------------------

def portfolio(total="1000", equity="0", bp="1000"):
    return {"data": {"total_value": total, "equity_value": equity, "cash": bp,
                     "buying_power": {"buying_power": bp, "display_currency": "USD"}}}


def positions(*rows, avg=None):
    """rows are (symbol, qty, sellable[, avg_cost]); a missing cost basis defaults to
    ``avg`` and, if that is None too, to a very low basis so the holding is never a loser."""
    out = []
    for r in rows:
        s, q, sell = r[:3]
        cost = r[3] if len(r) > 3 else (avg if avg is not None else 0.01)
        out.append({"symbol": s, "quantity": str(q), "shares_available_for_sells": str(sell),
                    "average_buy_price": str(cost)})
    return {"data": {"positions": out}}


def quotes(**prices):
    return quotes_at("2026-11-03T14:59:00Z", **prices)


def quotes_at(as_of, **prices):
    """Like ``quotes`` with an explicit ``venue_last_trade_time`` (None = omitted).
    Flat day: ``previous_close`` equals the price, so the day P&L is 0."""
    rows = []
    for s, p in prices.items():
        q = {"symbol": s, "bid_price": str(p), "ask_price": str(p), "last_trade_price": str(p),
             "previous_close": str(p), "state": "active", "has_traded": True}
        if as_of is not None:
            q["venue_last_trade_time"] = as_of
        rows.append({"quote": q})
    return {"data": {"results": rows}}


def _iso(dt):
    return dt.isoformat().replace("+00:00", "Z")


@pytest.fixture
def cli_env(tmp_path, monkeypatch):
    """CLI isolation: notional cap, no kill switch, market OPEN (tests opt out of
    the real clock here; the market-closed path has its own test)."""
    from settings import settings
    import execution.kill_switch as ks
    monkeypatch.setattr(settings, "ROBINHOOD_MAX_NOTIONAL_PER_ORDER", 500.0, raising=False)
    monkeypatch.setattr(ks, "KILL_SWITCH_FILE", tmp_path / "KILL_SWITCH", raising=False)
    # main() now reads the SOFT_HALT sentinel too (2026-11-18): isolate it as well.
    monkeypatch.setattr(ks, "SOFT_HALT_FILE", tmp_path / "SOFT_HALT", raising=False)
    monkeypatch.setattr(ap, "_market_open_now", lambda now: True)
    return tmp_path


#: An empty but readable get_equity_orders page: the CLI vetoes every BUY
#: without --open-orders, so every CLI test that expects a BUY to pass saves one.
NO_OPEN_ORDERS = {"data": {"orders": []}}


def _cli_args(tmp_path, files, extra=()):
    args = ["--output-dir", str(tmp_path), *extra]
    for name, payload in files.items():
        f = tmp_path / f"{name}.json"
        f.write_text(payload if isinstance(payload, str) else json.dumps(payload))
        args += [f"--{name}", str(f)]
    return args


def intent(symbol, side="buy", *, notional=200.0, qty=None, conviction=0.9, allow=True,
           order_type="market", bps=None, coid=None, ctx=None):
    d = {"client_order_id": coid or f"coid-{symbol}-{side}", "symbol": symbol, "side": side,
         "qty": qty, "target_notional": notional, "order_type": order_type,
         "conviction": conviction, "allow_place": allow, "gate_allowed": allow}
    if bps is not None:
        d["limit_offset_bps"] = bps
    if ctx is not None:
        d["context"] = ctx
    return d


def queue(*intents, mode="live", generated=NOW - timedelta(minutes=5), kill=False, sectors=None):
    q = {"mode": mode, "generated_at": generated.isoformat() if generated else None,
         "kill_switch_active": kill, "intents": list(intents)}
    if sectors is not None:
        q["symbol_sectors"] = sectors
    return q


def run(q, *, acct=None, qts=None, **kw):
    kw.setdefault("kill_switch_active", False)
    kw.setdefault("max_notional", 500.0)
    kw.setdefault("max_position_weight", 1.0)
    kw.setdefault("max_portfolio_gross", 2.0)
    acct = acct or ap.AccountState.from_mcp(portfolio(), positions())
    qts = qts if qts is not None else ap.quotes_from_mcp(quotes(AAPL=100.0, MSFT=50.0, F=12.34))
    return ap.preflight(q, acct, qts, now=NOW, **kw)


def only(report):
    (v,) = report.verdicts
    return v


# ---------------------------------------------------------------------------
# Parsers
# ---------------------------------------------------------------------------

class TestParsers:
    def test_account_from_real_shapes(self):
        a = ap.AccountState.from_mcp(portfolio(total="250", equity="0", bp="250.0000"),
                                     positions(("F", 3, 2)))
        assert (a.total_value, a.equity_value, a.buying_power) == (250.0, 0.0, 250.0)
        assert a.positions["F"] == ap.Holding(qty=3.0, sellable=2.0, avg_cost=0.01)

    def test_empty_positions_is_known_empty_not_unknown(self):
        assert ap.AccountState.from_mcp(portfolio(), {"data": {"positions": []}}).positions == {}

    def test_unreadable_positions_are_unknown(self):
        assert ap.AccountState.from_mcp(portfolio(), {"data": {"oops": 1}}).positions is None
        assert ap.AccountState.from_mcp(portfolio(), None).positions is None

    def test_paged_positions(self):
        pages = [positions(("A", 1, 1)), positions(("B", 2, 2))]
        assert set(ap.AccountState.from_mcp(portfolio(), pages).positions) == {"A", "B"}

    def test_missing_portfolio_values_are_none_not_zero(self):
        a = ap.AccountState.from_mcp({"data": {}}, positions())
        assert a.total_value is None and a.buying_power is None and a.equity_value is None

    def test_quotes_drop_halted_and_zero_prices(self):
        payload = quotes(F=12.0)
        payload["data"]["results"].append({"quote": {"symbol": "HALT", "last_trade_price": "5",
                                                     "state": "halted", "has_traded": True}})
        payload["data"]["results"].append({"quote": {"symbol": "ZERO", "bid_price": "0", "ask_price": "0",
                                                     "last_trade_price": "0", "state": "active"}})
        assert set(ap.quotes_from_mcp(payload)) == {"F"}

    def test_quote_side_choice(self):
        q = ap.Quote(bid=9.9, ask=10.1, last=10.0, as_of=None)
        assert q.price_for("buy") == 10.1 and q.price_for("sell") == 9.9
        assert ap.Quote(bid=None, ask=None, last=10.0, as_of=None).price_for("buy") == 10.0

    def test_approvals_empty_real_shape(self):
        assert ap.approvals_from_mcp({"data": {"approvals": []}}) == ([], 0)

    def test_approvals_identified_and_unidentified(self):
        payload = {"data": {"approvals": [
            {"approval_id": "a1", "symbol": "aapl", "side": "BUY"},
            {"approval_id": "a2", "order": {"symbol": "MSFT", "side": "SIDE_SELL"}},
            {"approval_id": "a3"},
        ]}}
        assert ap.approvals_from_mcp(payload) == ([("AAPL", "buy"), ("MSFT", "sell")], 1)


class TestCostBasisParsing:
    @staticmethod
    def _acct(row):
        base = {"symbol": "F", "quantity": "3", "shares_available_for_sells": "3"}
        return ap.AccountState.from_mcp(portfolio(), {"data": {"positions": [{**base, **row}]}})

    def test_average_buy_price_parsed(self):
        assert self._acct({"average_buy_price": "12.5000"}).positions["F"].avg_cost == 12.5

    def test_average_cost_fallback(self):
        assert self._acct({"average_cost": "11.25"}).positions["F"].avg_cost == 11.25

    def test_average_buy_price_wins_over_average_cost(self):
        assert self._acct({"average_buy_price": "10", "average_cost": "99"}).positions["F"].avg_cost == 10.0

    @pytest.mark.parametrize("bad", ["abc", "0", "-3", None, ""])
    def test_garbage_or_non_positive_is_none(self, bad):
        assert self._acct({"average_buy_price": bad}).positions["F"].avg_cost is None

    def test_absent_is_none(self):
        assert self._acct({}).positions["F"].avg_cost is None


class TestPortfolioHeat:
    @staticmethod
    def _acct(*rows, total="1000"):
        return ap.AccountState.from_mcp(portfolio(total=total), positions(*rows))

    def test_empty_account_is_zero(self):
        assert ap.portfolio_heat(self._acct(), {}) == 0.0

    def test_winners_only_is_zero(self):
        qts = ap.quotes_from_mcp(quotes(F=20.0, AAPL=100.0))
        assert ap.portfolio_heat(self._acct(("F", 10, 10, 15.0), ("AAPL", 1, 1, 100.0)), qts) == 0.0

    def test_one_loser_exact_fraction_and_winners_do_not_offset(self):
        qts = ap.quotes_from_mcp(quotes(F=12.0, AAPL=200.0))
        acct = self._acct(("F", 10, 10, 20.0), ("AAPL", 5, 5, 100.0))  # F loses 80, AAPL wins 500
        assert ap.portfolio_heat(acct, qts) == pytest.approx(0.08, abs=1e-9)

    def test_priced_off_bid_when_no_last(self):
        payload = {"data": {"results": [{"quote": {"symbol": "F", "bid_price": "12", "ask_price": "12.1",
                                                   "state": "active", "has_traded": True}}]}}
        qts = ap.quotes_from_mcp(payload)
        assert ap.portfolio_heat(self._acct(("F", 10, 10, 20.0)), qts) == pytest.approx(0.08, abs=1e-9)

    def test_missing_cost_basis_is_none(self):
        acct = ap.AccountState.from_mcp(portfolio(), {"data": {"positions": [
            {"symbol": "F", "quantity": "3", "shares_available_for_sells": "3"}]}})
        assert ap.portfolio_heat(acct, ap.quotes_from_mcp(quotes(F=12.0))) is None

    def test_missing_quote_for_held_symbol_is_none(self):
        assert ap.portfolio_heat(self._acct(("F", 10, 10, 20.0)), ap.quotes_from_mcp(quotes(AAPL=1.0))) is None

    def test_positions_unreadable_is_none(self):
        acct = ap.AccountState.from_mcp(portfolio(), None)
        assert ap.portfolio_heat(acct, {}) is None

    def test_losses_with_unknown_total_value_is_none(self):
        acct = ap.AccountState.from_mcp({"data": {}}, positions(("F", 10, 10, 20.0)))
        assert ap.portfolio_heat(acct, ap.quotes_from_mcp(quotes(F=12.0))) is None


class TestPreflightHeat:
    """BUY-only heat veto on the live Agentic account. The cap is always passed
    explicitly so the operator's real MAX_PORTFOLIO_HEAT never leaks in."""

    @staticmethod
    def _acct(avg):  # F: 10 sh quoted 12.34 -> loss (avg-12.34)*10 on a 1000 account
        return ap.AccountState.from_mcp(portfolio(total="1000", bp="1000"), positions(("F", 10, 10, avg)))

    def _run(self, q, acct, cap):
        return run(q, acct=acct, max_portfolio_heat=cap)

    def test_heat_under_cap_buy_passes(self):
        r = self._run(queue(intent("AAPL", notional=100.0)), self._acct(12.34), 0.10)
        v = only(r)
        assert ap.PORTFOLIO_HEAT_OVER_LIMIT not in v.reasons
        assert ap.PORTFOLIO_HEAT_UNAVAILABLE not in v.reasons
        assert v.passed

    def test_heat_over_cap_blocks_buy_but_not_sell(self):
        acct = self._acct(22.34)  # loss 100 -> heat 0.10
        q = queue(intent("AAPL", "buy", notional=100.0), intent("F", "sell", notional=None, qty=2))
        r = self._run(q, acct, 0.05)
        buy, sell = r.verdicts
        assert ap.PORTFOLIO_HEAT_OVER_LIMIT in buy.reasons and not buy.passed
        assert ap.PORTFOLIO_HEAT_OVER_LIMIT not in sell.reasons
        assert ap.PORTFOLIO_HEAT_UNAVAILABLE not in sell.reasons

    def test_heat_none_blocks_buy_as_unavailable(self):
        acct = ap.AccountState.from_mcp(portfolio(), {"data": {"positions": [
            {"symbol": "F", "quantity": "10", "shares_available_for_sells": "10"}]}})  # no cost basis
        v = only(self._run(queue(intent("AAPL", notional=100.0)), acct, 0.10))
        assert ap.PORTFOLIO_HEAT_UNAVAILABLE in v.reasons and not v.passed

    def test_cap_none_blocks_buy_as_unavailable(self, monkeypatch):
        from settings import settings
        monkeypatch.setattr(settings, "MAX_PORTFOLIO_HEAT", None, raising=False)
        v = only(self._run(queue(intent("AAPL", notional=100.0)), self._acct(12.34), None))
        assert ap.PORTFOLIO_HEAT_UNAVAILABLE in v.reasons

    def test_limits_carry_heat_and_cap(self):
        r = self._run(queue(intent("AAPL", notional=100.0)), self._acct(22.34), 0.05)
        assert r.limits["portfolio_heat"] == pytest.approx(0.10, abs=1e-9)
        assert r.limits["max_portfolio_heat"] == 0.05


# ---------------------------------------------------------------------------
# Run-level blockers
# ---------------------------------------------------------------------------

class TestRunBlockers:
    @pytest.mark.parametrize("q,kw,code", [
        (queue(intent("AAPL")), {"kill_switch_active": True}, ap.KILL_SWITCH_ACTIVE),
        (queue(intent("AAPL"), kill=True), {}, ap.KILL_SWITCH_ACTIVE),
        (queue(intent("AAPL"), generated=NOW - timedelta(minutes=ap.DEFAULT_STALE_AFTER_MINUTES + 1)), {},
         ap.QUEUE_STALE),
        (queue(intent("AAPL"), generated=None), {}, ap.QUEUE_TIMESTAMP_UNAVAILABLE),
        (queue(intent("AAPL"), mode="off"), {}, ap.MODE_OFF),
        (queue(intent("AAPL")), {"unidentified_pending_approvals": 1}, ap.PENDING_APPROVAL_UNIDENTIFIED),
    ])
    def test_blocker_vetoes_everything(self, q, kw, code):
        r = run(q, **kw)
        assert code in r.run_blockers
        assert not any(v.passed or v.placeable for v in r.verdicts)

    def test_clean_run_has_no_blockers_and_passes(self):
        r = run(queue(intent("AAPL")))
        assert r.run_blockers == []
        v = only(r)
        assert v.passed and v.placeable and v.reasons == []
        assert (v.qty, v.est_notional) == (2.0, 200.0)


# ---------------------------------------------------------------------------
# Per-intent checks
# ---------------------------------------------------------------------------

class TestPerIntent:
    def test_gate_blocked_in_live(self):
        assert ap.GATE_BLOCKED in only(run(queue(intent("AAPL", allow=False)))).reasons

    def test_review_mode_uses_gate_allowed_and_is_never_placeable(self):
        v = only(run(queue(intent("AAPL"), mode="review")))
        assert v.passed and not v.placeable

    def test_already_submitted_today(self):
        r = run(queue(intent("AAPL")), placed_dedup_keys=[make_dedup_key("AAPL", "buy", NOW)])
        assert ap.ALREADY_SUBMITTED_TODAY in only(r).reasons

    def test_yesterdays_submission_does_not_block(self):
        r = run(queue(intent("AAPL")), placed_dedup_keys=[make_dedup_key("AAPL", "buy", NOW - timedelta(days=1))])
        assert only(r).passed

    def test_pending_approval_same_symbol_side(self):
        r = run(queue(intent("AAPL")), pending_approvals=[("AAPL", "buy")])
        assert ap.APPROVAL_ALREADY_PENDING in only(r).reasons
        assert only(run(queue(intent("AAPL")), pending_approvals=[("AAPL", "sell")])).passed

    def test_quote_unavailable(self):
        v = only(run(queue(intent("TSLA"))))
        assert v.reasons == [ap.QUOTE_UNAVAILABLE] and v.qty is None and v.est_notional is None

    def test_qty_below_one_share_is_not_rounded_up(self):
        v = only(run(queue(intent("AAPL", notional=99.0))))
        assert ap.QTY_BELOW_ONE_SHARE in v.reasons and v.qty == 0.0

    def test_limit_buy_sized_off_the_limit_price(self):
        v = only(run(queue(intent("AAPL", notional=303.0, order_type="limit", bps=100))))
        assert v.limit_price == 101.0           # 100 * 1.01
        assert v.quote_price == 100.0           # the raw ask, before the limit padding
        assert v.qty == 3.0                     # floor(303 / 101)
        assert v.est_notional == 303.0 and v.passed
        sell = only(run(queue(intent("AAPL", "sell", qty=1)), acct=ap.AccountState.from_mcp(
            portfolio(), positions(("AAPL", 1, 1))), qts={"AAPL": Q(bid=99.0, ask=101.0)}))
        assert sell.quote_price == 99.0         # a SELL's quote price is the bid

    def test_market_intent_has_no_limit_price(self):
        assert only(run(queue(intent("AAPL")))).limit_price is None

    @pytest.mark.parametrize("cap", [0.0, -1.0])
    def test_notional_cap_unset(self, cap):
        assert ap.NOTIONAL_CAP_UNSET in only(run(queue(intent("AAPL")), max_notional=cap)).reasons

    def test_over_notional_cap(self):
        assert ap.OVER_NOTIONAL_CAP in only(run(queue(intent("AAPL", notional=600)), max_notional=500)).reasons

    def test_over_position_weight_uses_live_holding(self):
        acct = ap.AccountState.from_mcp(portfolio(total="1000", equity="300", bp="700"), positions(("AAPL", 3, 3)))
        # 3 held @100 = 300, +200 buy = 500 / 1000 = 0.5 > 0.4
        r = run(queue(intent("AAPL")), acct=acct, max_position_weight=0.4)
        assert ap.OVER_POSITION_WEIGHT in only(r).reasons
        assert only(run(queue(intent("AAPL")), acct=acct, max_position_weight=0.5)).passed

    def test_buy_with_unknown_account_values_vetoes(self):
        acct = ap.AccountState.from_mcp({"data": {}}, positions())
        assert ap.ACCOUNT_VALUES_UNAVAILABLE in only(run(queue(intent("AAPL")), acct=acct)).reasons

    def test_sell_full_exit_exact_qty_including_fraction(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", 2.5, 2.5)))
        v = only(run(queue(intent("AAPL", "sell", qty=2.5, notional=250)), acct=acct))
        assert v.passed and v.qty == 2.5

    def test_sell_exceeds_sellable(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", 5, 2)))
        v = only(run(queue(intent("AAPL", "sell", qty=5, notional=500)), acct=acct))
        assert ap.SELL_EXCEEDS_SELLABLE in v.reasons

    def test_sell_of_unheld_symbol(self):
        assert ap.SELL_EXCEEDS_SELLABLE in only(run(queue(intent("AAPL", "sell", qty=1)))).reasons

    def test_sell_with_unknown_positions(self):
        acct = ap.AccountState.from_mcp(portfolio(), None)
        assert ap.POSITIONS_UNAVAILABLE in only(run(queue(intent("AAPL", "sell", qty=1)), acct=acct)).reasons

    def test_trim_capped_at_sellable(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", 10, 3)))
        v = only(run(queue(intent("AAPL", "sell", qty=None, notional=1000)), acct=acct))
        assert v.qty == 3.0 and v.passed

    def test_malformed_intent(self):
        v = only(run(queue({"symbol": "AAPL", "side": "hold", "client_order_id": "x"})))
        assert v.reasons == [ap.INTENT_MALFORMED]

    @pytest.mark.parametrize("gate_mode", ["block", "size_down"])
    def test_every_opt_in_check_is_off_by_default(self, monkeypatch, gate_mode):
        """A plain BUY with none of the opt-in checks switched on passes: no
        earnings blackout, no Analyst-thesis/critical-gap check (check 10), no
        open-orders read, no regime re-check, and no context needed for any of
        them. Both ``HMM_REGIME_GATE_MODE`` values are exercised because the
        merged tests below ran under different ones.

        This is the one merged test for four byte-identical (AST-proven) tests
        that each ran this very call: ``test_earnings_blackout_off_by_default``
        (TestPerIntent), ``test_off_by_default_even_without_theses`` (TestCheck10),
        ``test_none_means_off`` (TestOpenOrdersInPreflight) and
        tests/test_agentic_preflight_regime_check.py::TestDisabled::
        ``test_disabled_ignores_missing_context`` (which pinned "block"; the other
        three ran under the default, "size_down")."""
        from settings import settings as _s
        monkeypatch.setattr(_s, "HMM_REGIME_GATE_MODE", gate_mode)
        assert only(run(queue(intent("AAPL")))).passed

    def test_earnings_blackout(self):
        q = queue(intent("AAPL"))
        soon = {"AAPL": NOW.date() + timedelta(days=2)}
        assert ap.EARNINGS_WITHIN_BLACKOUT in only(run(q, earnings_dates=soon, earnings_blackout_days=3)).reasons
        assert only(run(q, earnings_dates=soon, earnings_blackout_days=1)).passed
        assert only(run(q, earnings_dates={"AAPL": None}, earnings_blackout_days=3)).passed
        assert ap.EARNINGS_DATE_UNAVAILABLE in only(run(q, earnings_dates={}, earnings_blackout_days=3)).reasons

    def test_sells_never_blocked_by_earnings(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", 1, 1)))
        r = run(queue(intent("AAPL", "sell", qty=1)), acct=acct, earnings_dates={}, earnings_blackout_days=3)
        assert only(r).passed


# ---------------------------------------------------------------------------
# Cycle-wide buying power / gross
# ---------------------------------------------------------------------------

class TestCycleWide:
    def test_buys_together_must_fit_buying_power_highest_conviction_first(self):
        acct = ap.AccountState.from_mcp(portfolio(total="250", equity="0", bp="250"), positions())
        q = queue(intent("AAPL", notional=200, conviction=0.80),
                  intent("MSFT", notional=200, conviction=0.95))
        by = {v.symbol: v for v in run(q, acct=acct).verdicts}
        assert by["MSFT"].passed                                 # higher conviction wins
        assert ap.BUYING_POWER_EXHAUSTED in by["AAPL"].reasons    # each alone fits; together they don't

    def test_tie_break_is_deterministic(self):
        acct = ap.AccountState.from_mcp(portfolio(total="250", equity="0", bp="250"), positions())
        q = queue(intent("AAPL", notional=200, coid="b"), intent("MSFT", notional=200, coid="a"))
        by = {v.client_order_id: v.passed for v in run(q, acct=acct).verdicts}
        assert by == {"a": True, "b": False}

    def test_sells_do_not_consume_buying_power(self):
        acct = ap.AccountState.from_mcp(portfolio(total="250", equity="100", bp="200"), positions(("F", 10, 10)))
        q = queue(intent("F", "sell", qty=10), intent("AAPL", notional=200))
        assert all(v.passed for v in run(q, acct=acct).verdicts)

    def test_over_portfolio_gross(self):
        acct = ap.AccountState.from_mcp(portfolio(total="1000", equity="900", bp="1000"), positions())
        r = run(queue(intent("AAPL", notional=200)), acct=acct, max_portfolio_gross=1.0)
        assert ap.OVER_PORTFOLIO_GROSS in only(r).reasons

    def test_vetoed_buy_does_not_consume_buying_power(self):
        acct = ap.AccountState.from_mcp(portfolio(total="250", equity="0", bp="250"), positions())
        q = queue(intent("AAPL", notional=200, conviction=0.99, allow=False),
                  intent("MSFT", notional=200, conviction=0.5))
        by = {v.symbol: v for v in run(q, acct=acct).verdicts}
        assert by["MSFT"].passed and not by["AAPL"].passed


# ---------------------------------------------------------------------------
# Invariants (property-based)
# ---------------------------------------------------------------------------

_intent_st = st.builds(
    lambda i, side, notional, qty, conv, allow, bps: intent(
        f"S{i}", side, notional=notional, qty=qty if side == "sell" else None,
        conviction=conv, allow=allow, order_type="limit" if bps else "market", bps=bps or None,
        coid=f"c{i}{side}"),
    i=st.integers(0, 5), side=st.sampled_from(["buy", "sell"]),
    notional=st.floats(1, 5_000), qty=st.one_of(st.none(), st.floats(0.01, 50)),
    conv=st.floats(0, 1), allow=st.booleans(), bps=st.sampled_from([0, 10, 50]),
)


@hsettings(max_examples=150, deadline=None)
@example(intents=[intent("S0", "buy", notional=1.375, conviction=0.0, allow=False, coid="c0buy")],
         price=1.375, bp=0.0, held=0.0)  # round(1 * 1.375, 2) == 1.38: cent rounding, not an upsize
@given(intents=st.lists(_intent_st, max_size=6, unique_by=lambda d: d["client_order_id"]),
       price=st.floats(0.5, 900), bp=st.floats(0, 5_000), held=st.floats(0, 50))
def test_never_adds_flips_or_upsizes(intents, price, bp, held):
    acct = ap.AccountState.from_mcp(
        portfolio(total=str(bp + 1), equity="0", bp=str(bp)),
        positions(*[(f"S{i}", held, held) for i in range(6)]))
    qts = ap.quotes_from_mcp(quotes(**{f"S{i}": price for i in range(6)}))
    r = ap.preflight(queue(*intents), acct, qts, now=NOW, kill_switch_active=False,
                     max_notional=10_000, max_position_weight=10.0, max_portfolio_gross=10.0)
    assert [(v.client_order_id, v.side) for v in r.verdicts] == [(i["client_order_id"], i["side"]) for i in intents]
    for v, i in zip(r.verdicts, intents):
        if v.side == "buy" and v.est_notional is not None:
            # est_notional is rounded to cents, so allow half a cent of rounding
            assert v.est_notional <= i["target_notional"] + 0.005 + 1e-9
        if v.side == "sell" and v.qty is not None:
            assert v.qty <= (i["qty"] if i["qty"] is not None else held) + 1e-9
    spent = sum(v.est_notional for v in r.verdicts if v.passed and v.side == "buy")
    assert spent <= bp + 1e-6
    again = ap.preflight(queue(*intents), acct, qts, now=NOW, kill_switch_active=False,
                         max_notional=10_000, max_position_weight=10.0, max_portfolio_gross=10.0)
    assert again.to_dict() == r.to_dict()


def test_caps_default_to_settings(monkeypatch):
    from settings import settings
    monkeypatch.setattr(settings, "ROBINHOOD_MAX_NOTIONAL_PER_ORDER", 150.0, raising=False)
    r = ap.preflight(queue(intent("AAPL")), ap.AccountState.from_mcp(portfolio(), positions()),
                     ap.quotes_from_mcp(quotes(AAPL=100.0)), now=NOW, kill_switch_active=False)
    assert r.limits["max_notional_per_order"] == 150.0
    assert ap.OVER_NOTIONAL_CAP in only(r).reasons


# ---------------------------------------------------------------------------
# Persistence + CLI
# ---------------------------------------------------------------------------

class TestPersistence:
    def test_write_and_read_back_for_same_queue_only(self, tmp_path):
        q = queue(intent("AAPL"))
        r = run(q)
        path = ap.write_preflight(r, output_dir=tmp_path)
        assert path.name == ap.PREFLIGHT_FILENAME and not list(path.parent.glob("*.tmp"))
        back = ap.read_preflight_for_queue(q, output_dir=tmp_path)
        assert back["n_passed"] == 1 and back["queue_generated_at"] == q["generated_at"]
        other = queue(intent("AAPL"), generated=NOW - timedelta(minutes=1))
        assert ap.read_preflight_for_queue(other, output_dir=tmp_path) is None

    def test_read_missing_or_corrupt_is_none(self, tmp_path):
        q = queue(intent("AAPL"))
        assert ap.read_preflight_for_queue(q, output_dir=tmp_path) is None
        folder = tmp_path / "agentic" / ap.run_id_for(run(q))
        folder.mkdir(parents=True)
        (folder / ap.PREFLIGHT_FILENAME).write_text("{not json")
        assert ap.read_preflight_for_queue(q, output_dir=tmp_path) is None

    def test_cli_round_trip(self, cli_env, capsys):
        tmp_path = cli_env
        now = datetime.now(timezone.utc)
        gen = now - timedelta(minutes=2)
        (tmp_path / "execution_queue.json").write_text(json.dumps(queue(
            intent("F", notional=100, ctx={"decision_price": 12.34}), generated=gen,
            sectors={"F": "Consumer Cyclical"})))
        files = {"portfolio": portfolio(total="250", bp="250"), "positions": positions(),
                 "quotes": quotes_at(_iso(now - timedelta(minutes=1)), F=12.34),
                 "approvals": {"data": {"approvals": []}}, "open-orders": NO_OPEN_ORDERS}
        args = _cli_args(tmp_path, files)
        assert ap.main(args) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["n_passed"] == 1
        (v,) = out["verdicts"]
        assert v["qty"] == 8.0 and v["placeable"] is True       # floor(100 / 12.34)
        assert (tmp_path / "agentic").exists()
        assert out["run_blockers"] == []
        assert out["limits"]["max_quote_age_minutes"] == ap.DEFAULT_MAX_QUOTE_AGE_MINUTES
        assert out["limits"]["max_input_age_minutes"] == ap.DEFAULT_MAX_INPUT_AGE_MINUTES
        assert out["limits"]["market_open"] is True
        assert set(out["limits"]["input_ages_s"]) == {"portfolio", "positions", "quotes", "approvals",
                                                      "open_orders"}
        assert 50 <= v["quote_age_s"] <= 70 and v["spread_bps"] == 0.0

    def test_cli_unreadable_queue(self, tmp_path, capsys):
        args = ["--output-dir", str(tmp_path)]
        for name in ("portfolio", "positions", "quotes", "approvals"):
            p = tmp_path / f"{name}.json"
            p.write_text("{}")
            args += [f"--{name}", str(p)]
        assert ap.main(args) == 2
        assert "queue unreadable" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Plan check 10 (Phase 3): Analyst thesis / critical data gaps — opt-in
# ---------------------------------------------------------------------------

class TestCheck10:
    T_OK = {"coid-AAPL-buy": {"data_gaps": []}}

    # test_off_by_default_even_without_theses: merged into
    # TestPerIntent::test_every_opt_in_check_is_off_by_default (identical body).

    def test_missing_thesis_vetoes_when_on(self):
        r = run(queue(intent("AAPL")), critical_gap_fields=["forecast_30d"])
        assert only(r).reasons == [ap.THESIS_MISSING]
        assert r.limits["critical_gap_fields"] == ["forecast_30d"]

    def test_valid_thesis_passes(self):
        assert only(run(queue(intent("AAPL")), theses=self.T_OK, critical_gap_fields=["x"])).passed

    def test_invalid_thesis_vetoes(self):
        r = run(queue(intent("AAPL")), theses=self.T_OK, invalid_thesis_ids=["coid-AAPL-buy"],
                critical_gap_fields=["x"])
        assert ap.THESIS_INVALID in only(r).reasons

    def test_critical_gap_vetoes_noncritical_does_not(self):
        t = {"coid-AAPL-buy": {"data_gaps": ["forecast_30d", "analyst_ratings"]}}
        assert ap.CRITICAL_DATA_GAP in only(run(queue(intent("AAPL")), theses=t,
                                                 critical_gap_fields=["forecast_30d"])).reasons
        assert only(run(queue(intent("AAPL")), theses=t, critical_gap_fields=["regime"])).passed

    def test_cli_uses_research_earnings_and_theses(self, cli_env, capsys):
        from execution import agentic_research as ar
        tmp_path = cli_env
        gen = datetime.now(timezone.utc) - timedelta(minutes=2)
        q = queue(intent("F", notional=100, ctx={"decision_price": 12.0}),
                  intent("T", notional=100, ctx={"decision_price": 21.0}), generated=gen,
                  sectors={"F": "Consumer Cyclical", "T": "Communication Services"})
        (tmp_path / "execution_queue.json").write_text(json.dumps(q))
        run_dir = ar.run_dir_for_queue(q, tmp_path)
        run_dir.mkdir(parents=True)
        soon = (datetime.now(timezone.utc).date() + timedelta(days=1)).isoformat()
        (run_dir / ar.RESEARCH_FILENAME).write_text(json.dumps({"queue_generated_at": q["generated_at"], "symbols": {
            "F": {"next_earnings": {"date": soon, "source": "cal"}, "analyst_ratings": None, "data_gaps": ["analyst_ratings"]},
            "T": {"next_earnings": {"date": None, "reason": "none", "source": "cal"}, "analyst_ratings": None,
                  "data_gaps": ["analyst_ratings"]}}}))
        (run_dir / ar.THESES_FILENAME).write_text(json.dumps({"queue_generated_at": q["generated_at"], "theses": {
            "coid-T-buy": {"symbol": "T", "side": "buy", "thesis": "t", "invalidation": "i", "drivers": [],
                           "data_gaps": []}}}))
        args = ["--output-dir", str(tmp_path), "--blackout-days", "3", "--critical-gaps", "forecast_30d"]
        files = {"portfolio": portfolio(total="1000", bp="1000"), "positions": positions(),
                 "quotes": quotes_at(_iso(gen), F=12.0, T=21.0), "approvals": {"data": {"approvals": []}},
                 "open-orders": NO_OPEN_ORDERS}
        for name, payload in files.items():
            p = tmp_path / f"{name}.json"
            p.write_text(json.dumps(payload))
            args += [f"--{name}", str(p)]
        assert ap.main(args) == 0
        by = {v["symbol"]: v for v in json.loads(capsys.readouterr().out)["verdicts"]}
        assert ap.EARNINGS_WITHIN_BLACKOUT in by["F"]["reasons"]    # Scout's date fed the blackout
        assert ap.THESIS_MISSING in by["F"]["reasons"]              # no thesis for F
        assert by["T"]["passed"] is True                           # thesis present, no earnings


# ---------------------------------------------------------------------------
# 2026-11-14 review fixes (.claude/agentic_trading_review_fixes_implementation_plan.md)
# ---------------------------------------------------------------------------

class TestReadApprovals:
    """Finding #2: an unreadable approvals payload fails CLOSED; item state is respected."""

    @pytest.mark.parametrize("payload", [
        None,
        {"error": "upstream timeout"},
        {"data": None},
        {"data": {"pending": []}},                 # unknown key
        {"data": {"approvals": None}},
        "not a dict",
        [{"data": {"approvals": []}}, {"data": {"error": "page 2 failed"}}],  # one bad page
    ])
    def test_unrecognizable_shape_is_unreadable(self, payload):
        r = ap.read_approvals(payload)
        assert r.readable is False and r.pending == ()
        # the back-compat 2-tuple view fails closed too: one unidentified, never ([], 0)
        assert ap.approvals_from_mcp(payload) == ([], 1)

    def test_results_key_accepted(self):
        r = ap.read_approvals({"data": {"results": [{"symbol": "F", "side": "buy"}]}})
        assert r.readable and [(p.symbol, p.side) for p in r.pending] == [("F", "buy")]

    def test_paged_approvals(self):
        pages = [{"data": {"approvals": [{"symbol": "F", "side": "buy"}]}},
                 {"data": {"approvals": [{"symbol": "T", "side": "sell"}]}}]
        assert {(p.symbol, p.side) for p in ap.read_approvals(pages).pending} == {("F", "buy"), ("T", "sell")}

    @pytest.mark.parametrize("state", ["STATE_APPROVED", "declined", "EXPIRED", "cancelled", "canceled",
                                       "filled", "STATE_AUTO_APPROVED", "approval_state_rejected"])
    def test_terminal_states_do_not_block(self, state):
        r = ap.read_approvals({"data": {"approvals": [{"symbol": "F", "side": "buy", "state": state}]}})
        assert r.readable and r.pending == () and r.unidentified == 0 and r.n_terminal == 1

    def test_terminal_unidentified_item_is_not_counted(self):
        r = ap.read_approvals({"data": {"approvals": [{"approval_id": "x", "state": "expired"}]}})
        assert r.unidentified == 0 and r.pending == ()

    @pytest.mark.parametrize("item_state", [{"state": "STATE_PENDING"}, {"status": "pending"},
                                            {"state": "STATE_SOMETHING_NEW"}, {}])
    def test_pending_unknown_or_missing_state_counts_as_pending(self, item_state):
        r = ap.read_approvals({"data": {"approvals": [{"symbol": "F", "side": "buy", **item_state}]}})
        assert [(p.symbol, p.side) for p in r.pending] == [("F", "buy")]

    def test_nested_state_respected(self):
        item = {"approval_id": "a", "order": {"symbol": "F", "side": "SIDE_BUY", "state": "declined"}}
        assert ap.read_approvals({"data": {"approvals": [item]}}).pending == ()

    @pytest.mark.parametrize("item,amount", [
        ({"dollar_amount": "123.45"}, 123.45),
        ({"order": {"notional": {"amount": "50", "currency_code": "USD"}}}, 50.0),
        ({"quantity": "3", "limit_price": "10.5"}, 31.5),
        ({"order": {"quantity": "2", "price": "7"}}, 14.0),
        ({"quantity": "3"}, None),                  # no price on the item -> unknown, never guessed
        ({"dollar_amount": "0"}, None),
        ({"amount": "2"}, None),                    # ambiguous (shares?) -> not read as dollars
        ({}, None),
    ])
    def test_amount_extraction(self, item, amount):
        (p,) = ap.read_approvals({"data": {"approvals": [{"symbol": "F", "side": "buy", **item}]}}).pending
        assert p.notional == (pytest.approx(amount) if amount is not None else None)

    def test_approval_id_carried(self):
        (p,) = ap.read_approvals({"data": {"approvals": [{"approval_id": "a9", "symbol": "F",
                                                          "side": "buy"}]}}).pending
        assert p.approval_id == "a9"


class TestApprovalsInPreflight:
    def test_unreadable_blocks_the_run(self):
        r = run(queue(intent("AAPL")), approvals_readable=False)
        assert ap.APPROVALS_UNREADABLE in r.run_blockers and not only(r).passed

    def test_pending_buy_dollars_are_reserved_against_buying_power(self):
        acct = ap.AccountState.from_mcp(portfolio(total="1000", equity="0", bp="250"), positions())
        q = queue(intent("AAPL", notional=200))
        pend = [ap.PendingApproval("MSFT", "buy", 100.0)]
        r = run(q, acct=acct, pending_approvals=pend)
        assert ap.BUYING_POWER_EXHAUSTED in only(r).reasons      # 100 reserved + 200 > 250
        assert r.limits["pending_buy_reserved_notional"] == 100.0
        assert only(run(q, acct=acct, pending_approvals=[("MSFT", "buy", 50.0)])).passed

    def test_pending_buy_dollars_count_toward_gross(self):
        acct = ap.AccountState.from_mcp(portfolio(total="1000", equity="0", bp="1000"), positions())
        q = queue(intent("AAPL", notional=200))
        r = run(q, acct=acct, max_portfolio_gross=0.25, pending_approvals=[ap.PendingApproval("MSFT", "buy", 100.0)])
        assert ap.OVER_PORTFOLIO_GROSS in only(r).reasons        # (100 + 200) / 1000 > 0.25
        assert only(run(q, acct=acct, max_portfolio_gross=0.25)).passed

    @pytest.mark.parametrize("pend", [[("MSFT", "buy")], [ap.PendingApproval("MSFT", "buy", None)]])
    def test_unknown_pending_buy_amount_vetoes_every_buy_not_sells(self, pend):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("F", 5, 5)))
        q = queue(intent("AAPL", notional=200), intent("F", "sell", qty=5, notional=None))
        r = run(q, acct=acct, pending_approvals=pend)
        buy, sell = r.verdicts
        assert ap.PENDING_NOTIONAL_UNAVAILABLE in buy.reasons and not buy.passed
        assert ap.PENDING_NOTIONAL_UNAVAILABLE not in sell.reasons and sell.passed
        assert r.limits["pending_buy_reserved_notional"] is None

    def test_pending_sell_of_unknown_size_reserves_nothing(self):
        r = run(queue(intent("AAPL")), pending_approvals=[("MSFT", "sell")])
        assert only(r).passed and r.limits["pending_buy_reserved_notional"] == 0.0


class TestQuoteFreshness:
    """Finding #3 (per-intent): the quote's freshest timestamp must be within the window."""

    def test_off_unless_passed(self):
        qts = ap.quotes_from_mcp(quotes_at(None, AAPL=100.0))
        assert only(run(queue(intent("AAPL")), qts=qts)).passed

    def test_fresh_quote_passes(self):
        assert only(run(queue(intent("AAPL")), max_quote_age_minutes=15)).passed   # 60 s old

    def test_old_quote_is_stale(self):
        qts = ap.quotes_from_mcp(quotes_at(_iso(NOW - timedelta(minutes=20)), AAPL=100.0))
        v = only(run(queue(intent("AAPL")), qts=qts, max_quote_age_minutes=15))
        assert ap.QUOTE_STALE in v.reasons and v.quote_age_s == 1200.0

    def test_missing_timestamp_is_stale(self):
        qts = ap.quotes_from_mcp(quotes_at(None, AAPL=100.0))
        v = only(run(queue(intent("AAPL")), qts=qts, max_quote_age_minutes=15))
        assert ap.QUOTE_STALE in v.reasons and v.quote_age_s is None

    def test_sell_quote_staleness_vetoes_too(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", 1, 1)))
        qts = ap.quotes_from_mcp(quotes_at(None, AAPL=100.0))
        v = only(run(queue(intent("AAPL", "sell", qty=1)), acct=acct, qts=qts, max_quote_age_minutes=15))
        assert ap.QUOTE_STALE in v.reasons

    def test_freshest_real_timestamp_wins(self):
        payload = quotes_at(_iso(NOW - timedelta(hours=3)), AAPL=100.0)   # thin name: old last trade
        q = payload["data"]["results"][0]["quote"]
        q["updated_at"] = _iso(NOW - timedelta(seconds=30))
        q["venue_bid_time"] = "garbage"                                     # unparseable -> ignored
        quote = ap.quotes_from_mcp(payload)["AAPL"]
        assert quote.as_of == q["updated_at"]
        assert only(run(queue(intent("AAPL")), qts={"AAPL": quote}, max_quote_age_minutes=15)).passed


class TestRunFreshnessAndHours:
    """Finding #3 (run-level input age) and #9 (market hours)."""

    def test_market_closed_blocks(self):
        r = run(queue(intent("AAPL")), market_open=False)
        assert ap.MARKET_CLOSED in r.run_blockers and not only(r).passed

    @pytest.mark.parametrize("flag", [True, None])
    def test_market_open_or_unchecked_does_not_block(self, flag):
        assert ap.MARKET_CLOSED not in run(queue(intent("AAPL")), market_open=flag).run_blockers

    @pytest.mark.parametrize("ages,stale", [
        ({"portfolio": 30.0, "positions": 30.0, "quotes": 30.0, "approvals": 30.0}, False),
        ({"portfolio": 30.0, "positions": 601.0, "quotes": 30.0, "approvals": 30.0}, True),
        ({"portfolio": 30.0, "positions": None, "quotes": 30.0, "approvals": 30.0}, True),  # unknown age
    ])
    def test_input_age(self, ages, stale):
        r = run(queue(intent("AAPL")), input_ages_s=ages, max_input_age_minutes=10)
        assert (ap.INPUTS_STALE in r.run_blockers) is stale
        assert r.limits["input_ages_s"] == ages

    def test_input_age_off_unless_max_passed(self):
        r = run(queue(intent("AAPL")), input_ages_s={"portfolio": 99_999.0})
        assert ap.INPUTS_STALE not in r.run_blockers


class TestExitKindSizing:
    """Contract C2: SELL qty comes from the AGENTIC holding, not the queue's main-account qty."""

    def _v(self, held, sellable, **kw):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", held, sellable)))
        d = intent("AAPL", "sell", qty=10, notional=None)
        d.update(kw)
        return only(run(queue(d), acct=acct))

    def test_full_sells_the_agentic_sellable_keeping_fractions(self):
        v = self._v(4.5, 4.5, exit_kind="full")
        assert v.qty == 4.5 and v.passed and v.exit_kind == "full"

    def test_full_without_holding_fails_closed(self):
        d = intent("AAPL", "sell", qty=10, notional=None)
        d["exit_kind"] = "full"
        v = only(run(queue(d)))                                     # positions read fine: holds nothing
        assert v.reasons == [ap.SELL_EXCEEDS_SELLABLE] and v.qty is None

    def test_full_with_unreadable_positions_fails_closed(self):
        d = intent("AAPL", "sell", qty=10, notional=None)
        d["exit_kind"] = "full"
        v = only(run(queue(d), acct=ap.AccountState.from_mcp(portfolio(), None)))
        assert ap.POSITIONS_UNAVAILABLE in v.reasons and ap.SELL_EXCEEDS_SELLABLE in v.reasons

    def test_full_with_nothing_sellable(self):
        assert ap.SELL_EXCEEDS_SELLABLE in self._v(5, 0, exit_kind="full").reasons

    def test_fraction_floors_whole_shares(self):
        v = self._v(7, 7, exit_kind="fraction", exit_fraction=0.5)
        assert v.qty == 3.0 and v.passed

    def test_fraction_below_one_share(self):
        v = self._v(5, 5, exit_kind="fraction", exit_fraction=0.1)
        assert ap.QTY_BELOW_ONE_SHARE in v.reasons and v.qty == 0.0

    @pytest.mark.parametrize("frac", [None, 0.0, 1.0, 1.5, -0.2, "x"])
    def test_fraction_out_of_range_is_malformed(self, frac):
        assert self._v(5, 5, exit_kind="fraction", exit_fraction=frac).reasons == [ap.INTENT_MALFORMED]

    def test_unknown_exit_kind_is_malformed(self):
        assert self._v(5, 5, exit_kind="partial").reasons == [ap.INTENT_MALFORMED]

    def test_trim_keeps_todays_rule(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", 10, 3)))
        d = intent("AAPL", "sell", qty=None, notional=1000)
        d["exit_kind"] = "trim"
        v = only(run(queue(d), acct=acct))
        assert v.qty == 3.0 and v.passed

    def test_no_exit_kind_keeps_queue_qty(self):
        v = self._v(10, 10)
        assert v.qty == 10.0 and v.exit_kind is None


class TestMeasurement:
    """Finding #10: measurement only — never a veto; unmeasurable is None, never 0."""

    AS_OF = _iso(NOW - timedelta(seconds=90))

    def _quote(self, bid, ask, as_of=AS_OF):
        return {"AAPL": ap.Quote(bid=bid, ask=ask, last=100.0, as_of=as_of)}

    def _ctx_intent(self, **ctx):
        d = intent("AAPL", notional=400)
        d["context"] = ctx
        return d

    def test_values(self):
        v = only(run(queue(self._ctx_intent(decision_price=98.0)), qts=self._quote(99.9, 100.1)))
        assert v.spread_bps == 20.0 and v.quote_age_s == 90.0
        assert v.drift_vs_signal_pct == pytest.approx((100.1 - 98.0) / 98.0 * 100, abs=1e-4)
        assert v.passed                                             # measurement never vetoes

    def test_sell_drift_uses_the_bid(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", 1, 1)))
        d = intent("AAPL", "sell", qty=1)
        d["context"] = {"decision_price": 100.0}
        v = only(run(queue(d), acct=acct, qts=self._quote(99.0, 101.0)))
        assert v.drift_vs_signal_pct == pytest.approx(-1.0)

    @pytest.mark.parametrize("ctx", [None, {}, {"decision_price": None}, {"decision_price": 0},
                                     {"decision_price": "abc"}, {"decision_price": -5}])
    def test_drift_none_without_a_usable_decision_price(self, ctx):
        d = intent("AAPL", notional=400)
        if ctx is not None:
            d["context"] = ctx
        assert only(run(queue(d), qts=self._quote(99.9, 100.1))).drift_vs_signal_pct is None

    def test_spread_none_without_both_sides(self):
        v = only(run(queue(intent("AAPL", notional=400)), qts=self._quote(None, 100.1)))
        assert v.spread_bps is None

    def test_quote_age_none_without_timestamp(self):
        v = only(run(queue(intent("AAPL", notional=400)), qts=self._quote(99.9, 100.1, as_of=None)))
        assert v.quote_age_s is None and v.passed                  # off unless max_quote_age passed

    def test_serialized_in_preflight_json(self, tmp_path):
        q = queue(self._ctx_intent(decision_price=98.0))
        path = ap.write_preflight(run(q, qts=self._quote(99.9, 100.1), max_quote_age_minutes=15,
                                      market_open=True), output_dir=tmp_path)
        (v,) = json.loads(path.read_text())["verdicts"]
        for key in ("spread_bps", "quote_age_s", "drift_vs_signal_pct", "exit_kind"):
            assert key in v
        lim = json.loads(path.read_text())["limits"]
        for key in ("pending_buy_reserved_notional", "max_quote_age_minutes", "max_input_age_minutes",
                    "input_ages_s", "market_open"):
            assert key in lim


class TestCliReviewChecks:
    """The CLI enforces every new check by default."""

    def _setup(self, tmp_path, *, approvals=None, quote_age=timedelta(minutes=1), bp="1000"):
        now = datetime.now(timezone.utc)
        (tmp_path / "execution_queue.json").write_text(
            json.dumps(queue(intent("F", notional=100, ctx={"decision_price": 12.34}),
                             generated=now - timedelta(minutes=2), sectors={"F": "Consumer Cyclical"})))
        files = {"portfolio": portfolio(total="1000", bp=bp), "positions": positions(),
                 "quotes": quotes_at(_iso(now - quote_age), F=12.34),
                 "approvals": approvals if approvals is not None else {"data": {"approvals": []}},
                 "open-orders": NO_OPEN_ORDERS}
        return _cli_args(tmp_path, files)

    def _out(self, capsys):
        return json.loads(capsys.readouterr().out)

    def test_market_closed_by_default(self, cli_env, monkeypatch, capsys):
        monkeypatch.setattr(ap, "_market_open_now", lambda now: False)
        assert ap.main(self._setup(cli_env)) == 0
        out = self._out(capsys)
        assert ap.MARKET_CLOSED in out["run_blockers"] and out["n_passed"] == 0

    def test_market_hours_helper_failure_reads_closed(self, monkeypatch):
        import shared.market_hours as mh
        monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: (_ for _ in ()).throw(RuntimeError("x")))
        assert ap._market_open_now(datetime.now(timezone.utc)) is False

    def test_stale_input_file_blocks(self, cli_env, capsys):
        import os
        args = self._setup(cli_env)
        old = datetime.now(timezone.utc).timestamp() - 11 * 60
        os.utime(cli_env / "positions.json", (old, old))
        assert ap.main(args) == 0
        out = self._out(capsys)
        assert ap.INPUTS_STALE in out["run_blockers"] and out["limits"]["input_ages_s"]["positions"] >= 660

    def test_stale_quote_by_default(self, cli_env, capsys):
        assert ap.main(self._setup(cli_env, quote_age=timedelta(minutes=16))) == 0
        (v,) = self._out(capsys)["verdicts"]
        assert ap.QUOTE_STALE in v["reasons"]

    @pytest.mark.parametrize("approvals", [{"error": "boom"}, "{not json"])
    def test_unreadable_approvals_block_never_crash(self, cli_env, capsys, approvals):
        assert ap.main(self._setup(cli_env, approvals=approvals)) == 0
        out = self._out(capsys)
        assert ap.APPROVALS_UNREADABLE in out["run_blockers"] and out["n_passed"] == 0

    def test_pending_buy_without_amount_and_no_ledger_vetoes_buys(self, cli_env, capsys):
        appr = {"data": {"approvals": [{"approval_id": "a1", "symbol": "MSFT", "side": "buy"}]}}
        assert ap.main(self._setup(cli_env, approvals=appr)) == 0
        (v,) = self._out(capsys)["verdicts"]
        assert ap.PENDING_NOTIONAL_UNAVAILABLE in v["reasons"]

    @pytest.mark.parametrize("match", ["approval_id", "dedup_key"])
    def test_pending_buy_amount_from_placed_ledger_is_reserved(self, cli_env, capsys, match):
        from execution import receipts_store as rs
        rec = {"symbol": "MSFT", "side": "buy", "qty": 2, "target_notional": 200.0, "est_notional": 200.0,
               "client_order_id": "c-msft", "ts": datetime.now(timezone.utc).isoformat()}
        if match == "approval_id":
            rec["approval_id"] = "a1"
        rs.append_placed(rec, output_dir=cli_env)
        appr = {"data": {"approvals": [{"approval_id": "a1" if match == "approval_id" else "zz",
                                        "symbol": "MSFT", "side": "buy"}]}}
        assert ap.main(self._setup(cli_env, approvals=appr, bp="250")) == 0
        out = self._out(capsys)
        (v,) = out["verdicts"]
        assert out["limits"]["pending_buy_reserved_notional"] == 200.0
        assert ap.BUYING_POWER_EXHAUSTED in v["reasons"]             # 200 reserved + 98.72 > 250

    def test_yesterdays_ledger_record_does_not_size_todays_pending(self):
        now = datetime(2026, 11, 3, 15, 0, tzinfo=timezone.utc)
        placed = [{"dedup_key": make_dedup_key("MSFT", "buy", now - timedelta(days=1)),
                   "target_notional": 200.0, "approval_id": "old"}]
        (p,) = ap._with_ledger_notionals([ap.PendingApproval("MSFT", "buy", None, "new")], placed, now)
        assert p.notional is None


# ---------------------------------------------------------------------------
# 2026-11-14 trade-quality vetoes (.claude/agentic_trade_quality_vetoes_implementation_plan.md)
# ---------------------------------------------------------------------------

def Q(bid=100.0, ask=100.0, last=100.0, prev=100.0, as_of="2026-11-03T14:59:00Z"):
    return ap.Quote(bid=bid, ask=ask, last=last, as_of=as_of, previous_close=prev)


ALL_SIX = dict(max_spread_bps=ap.MAX_SPREAD_BPS, max_drift_pct=ap.MAX_DRIFT_PCT,
               open_orders=ap.OpenOrdersRead((), True), max_positions_per_sector=ap.MAX_POSITIONS_PER_SECTOR,
               max_daily_loss_pct=ap.MAX_DAILY_LOSS_PCT)
SECTORS = {"AAPL": "Technology", "MSFT": "Technology", "NVDA": "Technology", "F": "Consumer Cyclical",
           "XOM": "Energy"}


def good_buy(symbol="AAPL", **kw):
    kw.setdefault("ctx", {"decision_price": 100.0})
    return intent(symbol, **kw)


def orders_page(*rows):
    return {"data": {"orders": list(rows)}}


def order_row(sym="MSFT", side="buy", state="queued", qty="2", cum="0", typ="limit", price="50", **over):
    o = {"id": f"o-{sym}", "symbol": sym, "side": side, "state": state, "quantity": qty,
         "cumulative_quantity": cum, "type": typ, "price": price, "ref_id": f"ref-{sym}"}
    o.update(over)
    return o


class TestTradeQualityConstantsAndOptIn:
    def test_constants_match_the_plan(self):
        assert (ap.MAX_SPREAD_BPS, ap.MAX_DRIFT_PCT, ap.DECLINE_COOLDOWN_DAYS,
                ap.MAX_POSITIONS_PER_SECTOR, ap.MAX_DAILY_LOSS_PCT) == (50.0, 3.0, 5, 2, 2.0)

    def test_all_off_in_the_pure_function_by_default(self):
        # no context, no sectors, wide spread, no previous close: nothing vetoes unless asked
        qts = {"AAPL": Q(bid=90.0, ask=110.0, prev=None)}
        assert only(run(queue(intent("AAPL")), qts=qts)).passed

    def test_a_clean_buy_passes_all_six(self):
        r = run(queue(good_buy(), sectors=SECTORS), qts={"AAPL": Q()}, **ALL_SIX)
        assert only(r).passed and only(r).reasons == []

    def test_sells_are_never_vetoed_by_the_six(self):
        acct = ap.AccountState.from_mcp(portfolio(total="1000"), positions(("AAPL", 2, 2)))
        qts = {"AAPL": Q(bid=50.0, ask=150.0, last=50.0, prev=100.0)}       # wide spread, -10% day
        oo = ap.read_open_orders(orders_page(order_row("AAPL"), order_row("ZZZ", symbol=None)))
        r = run(queue(intent("AAPL", "sell", qty=2)), acct=acct, qts=qts,
                recent_declines=[("AAPL", "sell", NOW), ("AAPL", "buy", NOW)],
                **{**ALL_SIX, "open_orders": oo})                           # no symbol_sectors either
        assert only(r).passed, only(r).reasons


class TestSpreadVeto:
    @pytest.mark.parametrize("bid,ask,code", [
        (99.0, 101.0, ap.SPREAD_TOO_WIDE),      # 200 bps
        (99.75, 100.25, None),                  # exactly 50 bps: not wider than the cap
        (None, 100.0, ap.SPREAD_UNAVAILABLE),
        (100.0, None, ap.SPREAD_UNAVAILABLE),
    ])
    def test_rule(self, bid, ask, code):
        v = only(run(queue(good_buy()), qts={"AAPL": Q(bid=bid, ask=ask)}, max_spread_bps=50.0))
        assert (code in v.reasons) if code else v.passed
        if bid and ask:
            assert v.spread_bps == pytest.approx((ask - bid) / ((ask + bid) / 2) * 10_000, abs=0.01)

    def test_crossed_quote_vetoes_a_buy_locked_passes(self):
        v = only(run(queue(good_buy()), qts={"AAPL": Q(bid=100.5, ask=100.0)}, max_spread_bps=50.0))
        assert v.spread_bps < 0 and v.reasons == [ap.SPREAD_UNAVAILABLE]
        assert only(run(queue(good_buy()), qts={"AAPL": Q(bid=100.0, ask=100.0)}, max_spread_bps=50.0)).passed

    def test_crossed_quote_does_not_veto_a_sell(self):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", 2, 2)))
        v = only(run(queue(intent("AAPL", "sell", qty=2)), acct=acct,
                     qts={"AAPL": Q(bid=100.5, ask=100.0)}, max_spread_bps=50.0))
        assert v.passed and ap.SPREAD_UNAVAILABLE not in v.reasons


class TestSignalPriceVeto:
    def _v(self, ctx, ask=100.0, **kw):
        return only(run(queue(intent("AAPL", ctx=ctx)), qts={"AAPL": Q(ask=ask, bid=ask)},
                        max_drift_pct=3.0, **kw))

    def test_ask_above_the_pullback_zone_is_recorded_not_vetoed(self):
        # The advisory's Buy Zone sits below the signal price, so "above it" is
        # measured only (operator, 2026-11-14); drift decides.
        v = self._v({"buy_range": "Buy Zone: $95.00 - $99.00", "decision_price": 99.5})
        assert v.passed and v.above_buy_zone is True and v.buy_zone_high == 99.0
        assert ap.ABOVE_BUY_ZONE not in v.reasons

    def test_inside_a_zone_does_not_excuse_a_large_drift(self):
        v = self._v({"buy_range": "Hold Range: $80.00 - $120.00", "decision_price": 90.0})
        assert v.reasons == [ap.PRICE_RAN_UP] and v.above_buy_zone is False

    def test_a_zone_without_a_decision_price_still_vetoes(self):
        v = self._v({"buy_range": "$95 - $100"})
        assert v.reasons == [ap.SIGNAL_PRICE_UNAVAILABLE] and v.above_buy_zone is False

    @pytest.mark.parametrize("decision,code", [(96.0, ap.PRICE_RAN_UP), (97.5, None), (101.0, None)])
    def test_drift_without_a_zone(self, decision, code):
        # 100/96 = +4.17% (ran up); 100/97.5 = +2.56%; below the signal price is fine
        v = self._v({"buy_range": None, "decision_price": decision})
        assert (v.reasons == [code]) if code else v.passed

    def test_unparseable_zone_still_uses_drift(self):
        v = self._v({"buy_range": "Trim @ $110.00 | Stop @ $90.00", "decision_price": 90.0})
        assert v.reasons == [ap.PRICE_RAN_UP] and v.buy_zone_high is None

    @pytest.mark.parametrize("ctx", [None, {}, {"buy_range": "garbage", "decision_price": None}])
    def test_neither_available_vetoes(self, ctx):
        assert self._v(ctx).reasons == [ap.SIGNAL_PRICE_UNAVAILABLE]

    def test_drift_threshold_is_a_parameter(self):
        assert self._v({"decision_price": 96.0}).reasons == [ap.PRICE_RAN_UP]
        v = only(run(queue(intent("AAPL", ctx={"decision_price": 96.0})), qts={"AAPL": Q()}, max_drift_pct=5.0))
        assert v.passed


class TestParseBuyRange:
    @pytest.mark.parametrize("raw,expected", [
        ("Buy Zone: $95.00 - $99.00", (95.0, 99.0)),
        ("Hold Range: $1 - $2,000.00", (1.0, 2000.0)),
        ("10-10.5", (10.0, 10.5)),
        ("$1,234.50 – $1,300", (1234.5, 1300.0)),     # en dash
        ("$5.10—$5.40", (5.1, 5.4)),                  # em dash, no spaces
        ("5 to 6", (5.0, 6.0)),
        ("Trim @ $10.00 | Stop @ $9.00", None),
        ("$-5.00 - $10.00", None),                          # negative low end
        ("$10 - $9", None),                                 # inverted
        ("1-2 or 3-4", None),                               # ambiguous
        ("$0.00 - $5.00", None),                            # non-positive end
        ("", None), (None, None), (12.5, None), ("Buy Zone: n/a", None),
    ])
    def test_variants(self, raw, expected):
        assert ap.parse_buy_range(raw) == expected


class TestPreviousCloseParsing:
    def _q(self, **fields):
        row = {"symbol": "F", "last_trade_price": "10", "state": "active", **fields}
        return ap.quotes_from_mcp({"data": {"results": [{"quote": row}]}})["F"]

    def test_adjusted_preferred_then_plain_then_none(self):
        assert self._q(previous_close="9.5", adjusted_previous_close="9.4").previous_close == 9.4
        assert self._q(previous_close="9.5").previous_close == 9.5
        assert self._q(previous_close="0").previous_close is None
        assert self._q().previous_close is None


class TestDailyLoss:
    def _acct(self, total="1000", *rows):
        return ap.AccountState.from_mcp(portfolio(total=total), positions(*rows))

    def test_value(self):
        acct = self._acct("1000", ("AAPL", 2, 2), ("F", 10, 10))
        qts = {"AAPL": Q(last=95.0, prev=100.0), "F": Q(last=12.0, prev=11.5)}
        assert ap.daily_pnl_pct(acct, qts) == pytest.approx((2 * -5 + 10 * 0.5) / 1000 * 100)

    def test_nothing_held_is_a_real_zero(self):
        assert ap.daily_pnl_pct(self._acct("1000"), {}) == 0.0
        assert ap.daily_pnl_pct(self._acct("1000", ("AAPL", 0, 0)), {}) == 0.0

    @pytest.mark.parametrize("qts,total", [
        ({"AAPL": Q(prev=None)}, "1000"),           # no previous close
        ({"AAPL": Q(last=None)}, "1000"),           # no last trade
        ({}, "1000"),                               # no quote
        ({"AAPL": Q()}, None),                      # total value unknown
        ({"AAPL": Q()}, "0"),                       # degenerate total value
    ])
    def test_unmeasurable_is_none(self, qts, total):
        acct = ap.AccountState.from_mcp(portfolio(total=total) if total else {"data": {}},
                                        positions(("AAPL", 2, 2)))
        assert ap.daily_pnl_pct(acct, qts) is None

    def test_unreadable_positions_is_none(self):
        assert ap.daily_pnl_pct(ap.AccountState.from_mcp(portfolio(), None), {}) is None

    @pytest.mark.parametrize("last,code", [(89.0, ap.DAILY_LOSS_LIMIT),   # 2 × -11 / 1000 = -2.2%
                                           (90.0, None)])                  # exactly -2.0%: allowed
    def test_veto(self, last, code):
        acct = self._acct("1000", ("AAPL", 2, 2))
        qts = {"AAPL": Q(last=last, prev=100.0), "MSFT": Q()}
        r = run(queue(intent("MSFT")), acct=acct, qts=qts, max_daily_loss_pct=2.0)
        assert (only(r).reasons == [code]) if code else only(r).passed
        assert r.limits["daily_pnl_pct"] == pytest.approx(2 * (last - 100) / 1000 * 100)

    def test_unavailable_vetoes_every_buy(self):
        acct = self._acct("1000", ("AAPL", 2, 2))
        r = run(queue(intent("MSFT"), intent("F")), acct=acct,
                qts={"AAPL": Q(prev=None), "MSFT": Q(), "F": Q()}, max_daily_loss_pct=2.0)
        assert all(v.reasons == [ap.DAILY_LOSS_UNAVAILABLE] for v in r.verdicts)
        assert r.limits["daily_pnl_pct"] is None


class TestDeclines:
    def test_from_ledger_events(self):
        events = [{"ts": "2026-11-01T15:00:00+00:00", "state": "declined", "symbol": "AAPL", "side": "buy"},
                  {"ts": "2026-11-01T15:00:00+00:00", "state": "expired", "symbol": "MSFT", "side": "buy"},
                  {"ts": None, "state": "declined", "symbol": "F", "side": "buy"},
                  "garbage"]
        (d,) = ap.recent_declines_from(events)
        assert d[:2] == ("AAPL", "buy") and d[2] == datetime(2026, 11, 1, 15, tzinfo=timezone.utc)

    def test_from_payload_terminal_items_with_a_timestamp(self):
        payload = {"data": {"approvals": [
            {"symbol": "AAPL", "side": "buy", "state": "STATE_DECLINED",
             "created_at": "2026-10-30T15:00:00Z", "updated_at": "2026-11-02T15:00:00Z"},
            {"symbol": "MSFT", "side": "buy", "state": "declined"},               # no timestamp: skipped
            {"symbol": "F", "side": "buy", "state": "pending", "updated_at": "2026-11-02T15:00:00Z"},
            {"order": {"symbol": "NVDA", "side": "SIDE_BUY", "state": "denied",
                       "declined_at": "2026-11-02T16:00:00Z"}},
        ]}}
        got = {(s, side): ts for s, side, ts in ap.recent_declines_from((), payload)}
        assert set(got) == {("AAPL", "buy"), ("NVDA", "buy")}
        assert got[("AAPL", "buy")] == datetime(2026, 11, 2, 15, tzinfo=timezone.utc)   # latest stamp

    @pytest.mark.parametrize("days_ago,blocked", [(0, True), (4.9, True), (5, True), (5.1, False), (-1, True)])
    def test_cooldown_window(self, days_ago, blocked):
        r = run(queue(intent("AAPL")), recent_declines=[("AAPL", "buy", NOW - timedelta(days=days_ago))])
        assert (only(r).reasons == [ap.DECLINED_RECENTLY]) is blocked
        assert r.limits["recently_declined_buys"] == (["AAPL"] if blocked else [])

    def test_only_a_declined_buy_of_the_same_symbol_counts(self):
        r = run(queue(intent("AAPL")), recent_declines=[("AAPL", "sell", NOW), ("MSFT", "buy", NOW),
                                                        ("bad",), ("AAPL", "buy", "not a date")])
        assert only(r).passed


class TestSector:
    def _acct(self, *rows, total="10000"):
        return ap.AccountState.from_mcp(portfolio(total=total, bp="10000"), positions(*rows))

    def _qts(self):
        return {s: Q() for s in ("AAPL", "MSFT", "NVDA", "F", "XOM", "ETF1")}

    def _run(self, q, acct, **kw):
        return run(q, acct=acct, qts=self._qts(), max_positions_per_sector=2, **kw)

    def test_missing_map_vetoes_every_buy(self):
        r = self._run(queue(intent("AAPL"), intent("F")), self._acct())
        assert all(v.reasons == [ap.SECTOR_UNAVAILABLE] for v in r.verdicts)
        assert r.limits["symbol_sectors_available"] is False

    @pytest.mark.parametrize("val", [None, "", "Unknown", "n/a"])
    def test_unknown_intent_sector_vetoes(self, val):
        r = self._run(queue(intent("AAPL"), sectors={"AAPL": val}), self._acct())
        assert only(r).reasons == [ap.SECTOR_UNAVAILABLE] and only(r).sector is None

    def test_third_position_in_a_sector_is_vetoed(self):
        acct = self._acct(("AAPL", 1, 1), ("MSFT", 1, 1))
        v = only(self._run(queue(intent("NVDA"), sectors=SECTORS), acct))
        assert v.reasons == [ap.SECTOR_LIMIT] and v.sector == "Technology"

    def test_adding_to_a_held_symbol_is_not_a_new_position(self):
        acct = self._acct(("AAPL", 1, 1), ("MSFT", 1, 1))
        assert only(self._run(queue(intent("MSFT"), sectors=SECTORS), acct)).passed

    def test_zero_share_rows_do_not_count(self):
        acct = self._acct(("AAPL", 0, 0), ("MSFT", 1, 1))
        assert only(self._run(queue(intent("NVDA"), sectors=SECTORS), acct)).passed

    def test_cycle_survivors_count_highest_conviction_first(self):
        acct = self._acct(("AAPL", 1, 1))
        q = queue(intent("MSFT", conviction=0.6), intent("NVDA", conviction=0.9), sectors=SECTORS)
        by = {v.symbol: v for v in self._run(q, acct).verdicts}
        assert by["NVDA"].passed and by["MSFT"].reasons == [ap.SECTOR_LIMIT]

    def test_a_vetoed_buy_does_not_take_a_sector_slot(self):
        acct = self._acct(("AAPL", 1, 1))
        q = queue(intent("NVDA", conviction=0.9, allow=False), intent("MSFT", conviction=0.6), sectors=SECTORS)
        by = {v.symbol: v for v in self._run(q, acct).verdicts}
        assert by["MSFT"].passed and ap.GATE_BLOCKED in by["NVDA"].reasons

    def test_held_unknown_sector_is_its_own_bucket_and_is_disclosed(self):
        # AAPL (Tech) + ETF1 (unknown) held; a MSFT BUY makes 2 known Tech. ETF1
        # no longer counts worst-case in Tech, so the BUY passes; ETF1 is disclosed.
        acct = self._acct(("AAPL", 1, 1), ("ETF1", 3, 3))
        r = self._run(queue(intent("MSFT"), sectors={**SECTORS, "ETF1": None}), acct)
        assert only(r).passed
        assert r.limits["held_sector_unknown"] == ["ETF1"] and r.limits["sector_positions"] == {"technology": 1}

    def test_two_unknown_sector_holdings_no_longer_block_a_technology_buy(self):
        acct = self._acct(("ETF1", 3, 3), ("ETF2", 1, 1))
        qts = {**self._qts(), "ETF2": Q()}
        r = run(queue(intent("AAPL"), sectors={**SECTORS, "ETF1": None}), acct=acct, qts=qts,
                max_positions_per_sector=2)
        assert only(r).passed and only(r).sector == "Technology"
        assert r.limits["held_sector_unknown"] == ["ETF1", "ETF2"]       # ETF2 absent from the map

    def test_known_sector_limit_still_applies_beside_unknown_holdings(self):
        acct = self._acct(("AAPL", 1, 1), ("MSFT", 1, 1), ("ETF1", 3, 3))
        r = self._run(queue(intent("NVDA"), sectors={**SECTORS, "ETF1": None}), acct)
        assert only(r).reasons == [ap.SECTOR_LIMIT]                       # 3 known Tech > 2
        r2 = self._run(queue(intent("MSFT"), sectors={**SECTORS, "ETF1": None}), acct)
        assert only(r2).passed                                            # adding to a held name

    def test_buy_of_an_unknown_sector_symbol_still_vetoes(self):
        acct = self._acct(("ETF1", 3, 3))
        r = self._run(queue(intent("ETF1"), sectors={**SECTORS, "ETF1": None}), acct)
        assert only(r).reasons == [ap.SECTOR_UNAVAILABLE]

    def test_open_resting_buy_counts_toward_the_sector(self):
        acct = self._acct(("AAPL", 1, 1), ("MSFT", 1, 1))
        oo = ap.read_open_orders(orders_page(order_row("NVDA", qty="1", price="100")))
        q = queue(intent("XOM"), intent("TSM"), sectors={**SECTORS, "TSM": "Technology"})
        qts = {**self._qts(), "TSM": Q()}
        r = run(q, acct=acct, qts=qts, max_positions_per_sector=2, open_orders=oo)
        by = {v.symbol: v for v in r.verdicts}
        assert by["TSM"].reasons == [ap.SECTOR_LIMIT] and by["XOM"].passed
        assert r.limits["sector_positions"] == {"technology": 3}

    def test_pending_buy_approval_counts_toward_the_sector(self):
        acct = self._acct(("AAPL", 1, 1), ("MSFT", 1, 1))
        q = queue(intent("TSM"), sectors={**SECTORS, "TSM": "Technology"})
        qts = {**self._qts(), "TSM": Q()}
        pend = [ap.PendingApproval("NVDA", "buy", 100.0, "a1")]
        r = run(q, acct=acct, qts=qts, max_positions_per_sector=2, pending_approvals=pend)
        assert only(r).reasons == [ap.SECTOR_LIMIT]
        assert r.limits["sector_positions"]["technology"] == 3

    def test_pending_unknown_sector_is_disclosed_not_counted(self):
        acct = self._acct(("AAPL", 1, 1))
        pend = [ap.PendingApproval("ZZZ", "buy", 100.0, "a1")]           # not in the sector map
        r = self._run(queue(intent("MSFT"), sectors=SECTORS), acct, pending_approvals=pend)
        assert only(r).passed and r.limits["held_sector_unknown"] == ["ZZZ"]

    def test_sector_names_compare_case_insensitively(self):
        acct = self._acct(("AAPL", 1, 1), ("MSFT", 1, 1))
        r = self._run(queue(intent("NVDA"), sectors={**SECTORS, "AAPL": "technology ", "NVDA": "TECHNOLOGY"}), acct)
        assert only(r).reasons == [ap.SECTOR_LIMIT]

    def test_unreadable_positions_vetoes(self):
        r = self._run(queue(intent("AAPL"), sectors=SECTORS), ap.AccountState.from_mcp(portfolio(), None))
        assert ap.SECTOR_UNAVAILABLE in only(r).reasons

    def test_limit_is_a_parameter(self):
        acct = self._acct(("AAPL", 1, 1), ("MSFT", 1, 1))
        r = run(queue(intent("NVDA"), sectors=SECTORS), acct=acct, qts=self._qts(), max_positions_per_sector=3)
        assert only(r).passed


class TestReadOpenOrders:
    def test_open_states_kept_closed_and_sells_dropped(self):
        r = ap.read_open_orders(orders_page(
            order_row("A", state="queued"), order_row("B", state="unconfirmed"),
            order_row("C", state="confirmed"), order_row("D", state="partially_filled", cum="1"),
            order_row("E", state="filled"), order_row("G", state="cancelled"),
            order_row("H", state="ORDER_STATE_REJECTED"), order_row("S", side="sell")))
        assert r.readable and [o.symbol for o in r.orders] == ["A", "B", "C", "D"] and r.n_closed == 3
        assert r.orders[3].remaining_qty == 1.0

    @pytest.mark.parametrize("state", [None, "pending_cancel", "SOMETHING_NEW"])
    def test_unknown_or_missing_state_counts_as_open(self, state):
        (o,) = ap.read_open_orders(orders_page(order_row(state=state))).orders
        assert o.symbol == "MSFT"

    def test_fully_filled_but_still_open_has_nothing_left(self):
        assert ap.read_open_orders(orders_page(order_row(state="confirmed", qty="2", cum="2"))).orders == ()

    def test_limit_vs_market_price_fields(self):
        lim, mkt = ap.read_open_orders(orders_page(order_row("L", typ="limit", price="50"),
                                                   order_row("M", typ="market", price="60"))).orders
        assert (lim.limit_price, mkt.limit_price, mkt.stated_price) == (50.0, None, 60.0)

    @pytest.mark.parametrize("payload", [None, {"error": "x"}, {"data": {"orders": None}}, "nope",
                                         [orders_page(), {"data": {"oops": []}}], orders_page("not a row")])
    def test_unreadable(self, payload):
        assert ap.read_open_orders(payload).readable is False

    def test_pages_and_bare_lists(self):
        r = ap.read_open_orders([orders_page(order_row("A")), orders_page(order_row("B"))])
        assert [o.symbol for o in r.orders] == ["A", "B"]
        assert [o.symbol for o in ap.read_open_orders([order_row("C")]).orders] == ["C"]
        assert ap.read_open_orders({"data": {"results": []}}).readable


class TestOpenOrdersInPreflight:
    def _acct(self, bp="1000", total="1000", equity="0"):
        return ap.AccountState.from_mcp(portfolio(total=total, equity=equity, bp=bp), positions())

    def _run(self, q, oo, acct=None, **kw):
        qts = {"AAPL": Q(), "MSFT": Q(bid=50.0, ask=50.0, last=50.0, prev=50.0)}
        return run(q, acct=acct or self._acct(), qts=qts, open_orders=oo, **kw)

    # test_none_means_off (open_orders=None): merged into
    # TestPerIntent::test_every_opt_in_check_is_off_by_default (identical body).

    @pytest.mark.parametrize("oo", [ap.OpenOrdersRead((), False), ap.read_open_orders({"error": 1}),
                                    ap.read_open_orders(orders_page(order_row(symbol=None))),     # no symbol
                                    ap.read_open_orders(orders_page(order_row(side=None))),       # no side
                                    ap.read_open_orders(orders_page(order_row(qty=None)))])       # no amount
    def test_unknown_vetoes_every_buy_not_sells(self, oo):
        acct = ap.AccountState.from_mcp(portfolio(), positions(("AAPL", 1, 1)))
        r = self._run(queue(intent("AAPL"), intent("AAPL", "sell", qty=1)), oo, acct=acct)
        buy, sell = r.verdicts
        assert buy.reasons == [ap.OPEN_ORDERS_UNAVAILABLE] and sell.passed
        assert r.limits["open_buy_reserved_notional"] is None and r.limits["reserved_notional_total"] is None

    def test_open_buy_of_the_same_symbol(self):
        r = self._run(queue(intent("MSFT")), ap.read_open_orders(orders_page(order_row("MSFT"))))
        assert only(r).reasons == [ap.OPEN_BUY_ORDER_EXISTS]

    def test_open_buy_dollars_reserved_against_buying_power(self):
        oo = ap.read_open_orders(orders_page(order_row("MSFT", qty="2", typ="limit", price="50")))   # $100
        r = self._run(queue(intent("AAPL", notional=200)), oo, acct=self._acct(bp="250"))
        assert only(r).reasons == [ap.BUYING_POWER_EXHAUSTED]                # 100 + 200 > 250
        assert r.limits["open_buy_reserved_notional"] == 100.0
        assert r.limits["open_buy_notional_by_symbol"] == {"MSFT": 100.0}
        assert only(self._run(queue(intent("AAPL", notional=200)), oo, acct=self._acct(bp="300"))).passed

    def test_open_buy_dollars_count_toward_gross(self):
        oo = ap.read_open_orders(orders_page(order_row("MSFT", qty="2", price="50")))
        r = self._run(queue(intent("AAPL", notional=200)), oo, max_portfolio_gross=0.25)
        assert only(r).reasons == [ap.OVER_PORTFOLIO_GROSS]                  # (100 + 200) / 1000

    def test_market_order_priced_off_this_cycles_ask_else_its_stated_price(self):
        oo = ap.read_open_orders(orders_page(order_row("MSFT", typ="market", price="70", qty="3"),
                                             order_row("ZZZ", typ="market", price="10", qty="1")))
        r = self._run(queue(intent("AAPL")), oo)
        assert r.limits["open_buy_notional_by_symbol"] == {"MSFT": 150.0, "ZZZ": 10.0}

    def test_remaining_after_partial_fill(self):
        oo = ap.read_open_orders(orders_page(order_row("MSFT", state="partially_filled", qty="5", cum="3")))
        assert self._run(queue(intent("AAPL")), oo).limits["open_buy_reserved_notional"] == 100.0

    def test_symbol_open_buy_counts_in_its_weight(self):
        # OPEN_BUY_ORDER_EXISTS vetoes it anyway; the weight check must see the open dollars too
        oo = ap.read_open_orders(orders_page(order_row("MSFT", qty="4", price="50")))       # $200
        r = self._run(queue(intent("MSFT", notional=100)), oo, max_position_weight=0.25)
        assert ap.OVER_POSITION_WEIGHT in only(r).reasons                   # (200 + 100) / 1000 > 0.25
        r2 = self._run(queue(intent("MSFT", notional=100)), oo, max_position_weight=0.35)
        assert ap.OVER_POSITION_WEIGHT not in only(r2).reasons

    def test_open_order_that_is_a_pending_request_is_reserved_once_at_the_larger_amount(self):
        oo = ap.read_open_orders(orders_page(order_row("MSFT", qty="2", price="50", id="ord-9")))    # $100
        pend = [ap.PendingApproval("MSFT", "buy", 80.0, "a1", None, ("ord-9",))]
        r = self._run(queue(intent("AAPL", notional=200)), oo, pending_approvals=pend, acct=self._acct(bp="310"))
        assert only(r).passed                                                # 100 + 200 <= 310
        assert r.limits["open_orders_matched_to_pending"] == 1
        assert r.limits["pending_buy_reserved_notional"] == 100.0
        assert r.limits["open_buy_reserved_notional"] == 0.0
        assert r.limits["reserved_notional_total"] == 100.0

    def test_unlinked_pending_and_open_order_are_both_reserved(self):
        oo = ap.read_open_orders(orders_page(order_row("MSFT", qty="2", price="50")))
        pend = [ap.PendingApproval("MSFT", "buy", 80.0, "a1")]
        r = self._run(queue(intent("AAPL", notional=200)), oo, pending_approvals=pend, acct=self._acct(bp="310"))
        assert only(r).reasons == [ap.BUYING_POWER_EXHAUSTED]                 # 80 + 100 + 200 > 310
        assert r.limits["reserved_notional_total"] == 180.0

    def test_link_by_ref_id_resolves_an_unknown_pending_amount(self):
        oo = ap.read_open_orders(orders_page(order_row("MSFT", qty="2", price="50", ref_id="ref-x")))
        pend = [ap.PendingApproval("MSFT", "buy", None, "a1", None, ("ref-x",))]
        r = self._run(queue(intent("AAPL", notional=200)), oo, pending_approvals=pend)
        assert only(r).passed and r.limits["pending_buy_reserved_notional"] == 100.0


class TestApprovalLinks:
    def test_read_approvals_collects_order_ids_not_the_approval_id(self):
        item = {"approval_id": "a1", "symbol": "F", "side": "buy", "ref_id": "r1",
                "order": {"id": "o1", "symbol": "F", "side": "buy"}}
        (p,) = ap.read_approvals({"data": {"approvals": [item]}}).pending
        assert p.approval_id == "a1" and set(p.linked_ids) == {"r1", "o1"}

    def test_ledger_links_only_on_an_approval_id_match(self):
        placed = [{"approval_id": "a1", "mcp_order_id": "o1", "ref_id": "r1", "est_notional": 90.0,
                   "dedup_key": make_dedup_key("F", "buy", NOW)},
                  {"dedup_key": make_dedup_key("T", "buy", NOW), "mcp_order_id": "o2", "est_notional": 50.0}]
        by_id, by_key = ap._with_ledger_notionals(
            [ap.PendingApproval("F", "buy", None, "a1"), ap.PendingApproval("T", "buy", None, "zz")], placed, NOW)
        assert by_id.notional == 90.0 and set(by_id.linked_ids) == {"o1", "r1"}
        assert by_key.notional == 50.0 and by_key.linked_ids == ()          # sized, never linked

    def test_known_amount_still_gets_links(self):
        (p,) = ap._with_ledger_notionals([ap.PendingApproval("F", "buy", 40.0, "a1")],
                                         [{"approval_id": "a1", "ref_id": "r1", "est_notional": 90.0}], NOW)
        assert p.notional == 40.0 and p.linked_ids == ("r1",)


class TestStrategyField:
    @pytest.mark.parametrize("fields,expected", [({"strategy_id": "main_pipeline", "strategy": "x"}, "main_pipeline"),
                                                 ({"strategy": "composite [RISK ON]"}, "composite [RISK ON]"),
                                                 ({"strategy_id": "  ", "strategy": None}, None), ({}, None)])
    def test_strategy(self, fields, expected, tmp_path):
        d = intent("AAPL")
        d.update(fields)
        r = run(queue(d))
        assert only(r).strategy == expected
        (v,) = json.loads(ap.write_preflight(r, output_dir=tmp_path).read_text())["verdicts"]
        assert v["strategy"] == expected


def test_trade_quality_fields_serialized(tmp_path):
    r = run(queue(good_buy(ctx={"buy_range": "$90 - $110", "decision_price": 100.0}), sectors=SECTORS),
            qts={"AAPL": Q()},
            recent_declines=[], **ALL_SIX)
    doc = json.loads(ap.write_preflight(r, output_dir=tmp_path).read_text())
    (v,) = doc["verdicts"]
    assert v["sector"] == "Technology" and v["buy_zone_high"] == 110.0 and v["passed"] is True
    assert v["above_buy_zone"] is False
    for key in ("open_orders_checked", "open_buy_reserved_notional", "open_buy_notional_by_symbol",
                "open_orders_matched_to_pending", "reserved_notional_total", "max_spread_bps", "max_drift_pct",
                "decline_cooldown_days", "recently_declined_buys", "max_positions_per_sector",
                "sector_positions", "held_sector_unknown", "symbol_sectors_available", "daily_pnl_pct",
                "max_daily_loss_pct"):
        assert key in doc["limits"], key
    assert doc["limits"]["daily_pnl_pct"] == 0.0 and doc["limits"]["open_orders_checked"] is True


class TestCliTradeQuality:
    """The CLI enforces all six by default; the three flags reach the pure function."""

    def _setup(self, tmp_path, *, open_orders=NO_OPEN_ORDERS, ctx=None, sectors=None, bid=12.34, ask=12.34,
               approvals=None):
        now = datetime.now(timezone.utc)
        q = queue(intent("F", notional=100, ctx=ctx if ctx is not None else {"decision_price": 12.34}),
                  generated=now - timedelta(minutes=2),
                  sectors=sectors if sectors is not None else {"F": "Consumer Cyclical"})
        (tmp_path / "execution_queue.json").write_text(json.dumps(q))
        qt = quotes_at(_iso(now - timedelta(minutes=1)), F=12.34)
        qt["data"]["results"][0]["quote"].update(bid_price=str(bid), ask_price=str(ask))
        files = {"portfolio": portfolio(total="1000", bp="1000"), "positions": positions(), "quotes": qt,
                 "approvals": approvals if approvals is not None else {"data": {"approvals": []}}}
        if open_orders is not None:
            files["open-orders"] = open_orders
        return files

    def _main(self, tmp_path, files, capsys, extra=()):
        assert ap.main(_cli_args(tmp_path, files, extra)) == 0
        return json.loads(capsys.readouterr().out)

    def test_defaults_recorded(self, cli_env, capsys):
        out = self._main(cli_env, self._setup(cli_env), capsys)
        lim = out["limits"]
        assert out["n_passed"] == 1
        assert (lim["max_spread_bps"], lim["max_drift_pct"], lim["max_positions_per_sector"],
                lim["max_daily_loss_pct"], lim["decline_cooldown_days"]) == (50.0, 3.0, 2, 2.0, 5)
        assert lim["open_orders_checked"] is True and lim["daily_pnl_pct"] == 0.0

    @pytest.mark.parametrize("open_orders", [None, "{not json", {"error": "boom"}])
    def test_open_orders_missing_or_unreadable_vetoes_every_buy(self, cli_env, capsys, open_orders):
        (v,) = self._main(cli_env, self._setup(cli_env, open_orders=open_orders), capsys)["verdicts"]
        assert v["reasons"] == [ap.OPEN_ORDERS_UNAVAILABLE]

    def test_open_orders_file_age_is_checked(self, cli_env, capsys):
        out = self._main(cli_env, self._setup(cli_env), capsys)
        assert "open_orders" in out["limits"]["input_ages_s"]

    def test_max_spread_flag(self, cli_env, capsys):
        files = self._setup(cli_env, bid=12.30, ask=12.38)          # ~65 bps
        (v,) = self._main(cli_env, files, capsys)["verdicts"]
        assert v["reasons"] == [ap.SPREAD_TOO_WIDE]
        (v,) = self._main(cli_env, files, capsys, ["--max-spread-bps", "80"])["verdicts"]
        assert v["passed"] is True

    def test_max_drift_flag(self, cli_env, capsys):
        files = self._setup(cli_env, ctx={"decision_price": 11.8})   # +4.6%
        (v,) = self._main(cli_env, files, capsys)["verdicts"]
        assert v["reasons"] == [ap.PRICE_RAN_UP]
        (v,) = self._main(cli_env, files, capsys, ["--max-drift-pct", "5"])["verdicts"]
        assert v["passed"] is True

    def test_queue_without_symbol_sectors_vetoes(self, cli_env, capsys):
        files = self._setup(cli_env)
        q = json.loads((cli_env / "execution_queue.json").read_text())
        del q["symbol_sectors"]
        (cli_env / "execution_queue.json").write_text(json.dumps(q))
        (v,) = self._main(cli_env, files, capsys)["verdicts"]
        assert v["reasons"] == [ap.SECTOR_UNAVAILABLE]

    def test_declines_read_from_the_approvals_ledger(self, cli_env, capsys):
        from execution import receipts_store as rs
        rs.append_approval_event({"approval_id": "a1", "state": "declined", "symbol": "F", "side": "buy",
                                  "ts": (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()},
                                 output_dir=cli_env)
        (v,) = self._main(cli_env, self._setup(cli_env), capsys)["verdicts"]
        assert v["reasons"] == [ap.DECLINED_RECENTLY]

    def test_declines_read_from_the_approvals_payload(self, cli_env, capsys):
        appr = {"data": {"approvals": [{"symbol": "F", "side": "buy", "state": "declined",
                                        "updated_at": _iso(datetime.now(timezone.utc) - timedelta(days=1))}]}}
        (v,) = self._main(cli_env, self._setup(cli_env, approvals=appr), capsys)["verdicts"]
        assert v["reasons"] == [ap.DECLINED_RECENTLY]


def test_one_pending_request_absorbs_at_most_one_open_order():
    oo = ap.read_open_orders(orders_page(order_row("MSFT", qty="2", price="50", id="o1", ref_id="r"),
                                         order_row("MSFT", qty="1", price="50", id="o2", ref_id="r")))
    pend = [ap.PendingApproval("MSFT", "buy", 10.0, "a1", None, ("r",))]
    r = run(queue(intent("AAPL")), qts={"AAPL": Q(), "MSFT": Q(bid=50, ask=50, last=50, prev=50)},
            open_orders=oo, pending_approvals=pend)
    assert r.limits["open_orders_matched_to_pending"] == 1
    assert r.limits["reserved_notional_total"] == 150.0          # max(10, 100) + 50, never 100


# ---------------------------------------------------------------------------
# 2026-11-16 review fixes (.claude/agentic_review_fixes_implementation_plan.md)
# ---------------------------------------------------------------------------

def _qrow(sym, price, as_of="2026-11-03T14:59:00Z", **over):
    q = {"symbol": sym, "bid_price": str(price), "ask_price": str(price), "last_trade_price": str(price),
         "previous_close": str(price), "state": "active", "has_traded": True, "venue_last_trade_time": as_of}
    q.update(over)
    return {"quote": q}


class TestQuotePages:
    def test_two_page_responses_merge(self):
        pages = [{"data": {"results": [_qrow("AAPL", 100)]}, "guide": "x"},
                 {"data": {"results": [_qrow("MSFT", 50)]}}]
        got = ap.quotes_from_mcp(pages)
        assert set(got) == {"AAPL", "MSFT"} and got["MSFT"].ask == 50.0

    def test_list_of_bare_payloads_merges(self):
        got = ap.quotes_from_mcp([{"results": [_qrow("AAPL", 100)]}, {"results": [_qrow("F", 12)]}])
        assert set(got) == {"AAPL", "F"}

    def test_single_response_unchanged(self):
        payload = quotes(AAPL=100.0, F=12.34)
        got = ap.quotes_from_mcp(payload)
        assert got == {"AAPL": ap.Quote(bid=100.0, ask=100.0, last=100.0, as_of="2026-11-03T14:59:00Z",
                                        previous_close=100.0),
                       "F": ap.Quote(bid=12.34, ask=12.34, last=12.34, as_of="2026-11-03T14:59:00Z",
                                     previous_close=12.34)}

    def test_bare_list_of_rows_unchanged(self):
        got = ap.quotes_from_mcp([{"symbol": "F", "bid_price": "12", "ask_price": "12.1",
                                   "last_trade_price": "12.05"}])
        assert got == {"F": ap.Quote(bid=12.0, ask=12.1, last=12.05, as_of=None)}
        assert set(ap.quotes_from_mcp([_qrow("AAPL", 100), _qrow("F", 12)])) == {"AAPL", "F"}

    def test_same_symbol_on_two_pages_keeps_the_freshest(self):
        newer = {"data": {"results": [_qrow("AAPL", 101, as_of="2026-11-03T14:59:00Z")]}}
        older = {"data": {"results": [_qrow("AAPL", 99, as_of="2026-11-03T14:50:00Z")]}}
        assert ap.quotes_from_mcp([newer, older])["AAPL"].ask == 101.0
        assert ap.quotes_from_mcp([older, newer])["AAPL"].ask == 101.0

    def test_timestamped_row_beats_untimed_and_tie_goes_to_the_later_page(self):
        untimed = {"data": {"results": [_qrow("AAPL", 90, as_of=None)]}}
        timed = {"data": {"results": [_qrow("AAPL", 100)]}}
        assert ap.quotes_from_mcp([timed, untimed])["AAPL"].ask == 100.0
        a = {"data": {"results": [_qrow("AAPL", 100)]}}
        b = {"data": {"results": [_qrow("AAPL", 102)]}}
        assert ap.quotes_from_mcp([a, b])["AAPL"].ask == 102.0

    def test_a_fresher_halted_row_drops_the_symbol(self):
        old_active = {"data": {"results": [_qrow("AAPL", 100, as_of="2026-11-03T14:50:00Z")]}}
        new_halted = {"data": {"results": [_qrow("AAPL", 100, as_of="2026-11-03T14:59:00Z", state="halted")]}}
        assert "AAPL" not in ap.quotes_from_mcp([old_active, new_halted])
        assert "AAPL" in ap.quotes_from_mcp([new_halted, {"data": {"results": [
            _qrow("AAPL", 100, as_of="2026-11-03T15:00:00Z")]}}])

    def test_unreadable_page_is_skipped_not_fatal(self):
        assert set(ap.quotes_from_mcp([{"data": {"oops": 1}}, {"data": {"results": [_qrow("F", 12)]}}])) == {"F"}


class TestDuplicatePositions:
    def test_symbol_on_two_pages_makes_positions_unreadable(self, caplog):
        pages = [positions(("AAPL", 1, 1)), positions(("AAPL", 5, 5))]
        with caplog.at_level("WARNING", logger="execution.agentic_preflight"):
            assert ap.AccountState.from_mcp(portfolio(), pages).positions is None
        assert "appears twice" in caplog.text

    def test_case_insensitive_repeat_too(self):
        pages = [positions(("aapl", 1, 1)), positions(("AAPL", 5, 5))]
        assert ap.AccountState.from_mcp(portfolio(), pages).positions is None

    def test_repeat_vetoes_sells_and_buys_fail_closed(self):
        acct = ap.AccountState.from_mcp(portfolio(), [positions(("AAPL", 1, 1)), positions(("AAPL", 5, 5))])
        r = run(queue(intent("AAPL", "sell", qty=1)), acct=acct)
        assert ap.POSITIONS_UNAVAILABLE in only(r).reasons


class TestDailyPnlPortfolioBasis:
    @staticmethod
    def _acct(total, *rows, **prev_fields):
        p = portfolio(total=total)
        p["data"].update(prev_fields)
        return ap.AccountState.from_mcp(p, positions(*rows))

    def test_previous_close_field_parsed_best_first(self):
        a = self._acct("1000", equity_previous_close="990", adjusted_equity_previous_close="995")
        assert (a.previous_close_value, a.previous_close_field) == (995.0, "adjusted_equity_previous_close")
        b = self._acct("1000", portfolio_equity_previous_close="980")
        assert (b.previous_close_value, b.previous_close_field) == (980.0, "portfolio_equity_previous_close")
        c = self._acct("1000", equity_previous_close="garbage")
        assert (c.previous_close_value, c.previous_close_field) == (None, None)

    def test_portfolio_basis_used_when_present(self):
        acct = self._acct("975", ("AAPL", 2, 2), adjusted_equity_previous_close="1000")
        pct, src = ap.daily_pnl(acct, {"AAPL": Q(last=100.0, prev=100.0)})
        assert src == ap.DAILY_PNL_FROM_PORTFOLIO and pct == pytest.approx(-2.5)
        assert ap.daily_pnl_pct(acct, {"AAPL": Q(last=100.0, prev=100.0)}) == pytest.approx(-2.5)

    def test_today_bought_position_is_marked_at_its_fill(self):
        # Bought 10 NEW today at $95 (prev close $110, now $94): really -$10.
        # The per-position estimate reads 10 x (94 - 110) = -$160 (-16% of
        # $990) and wrongly vetoes; total vs previous close sees only the real -$10.
        acct = self._acct("990", ("NEW", 10, 10), equity_previous_close="1000")
        qts = {"NEW": Q(last=94.0, prev=110.0), "MSFT": Q()}
        assert ap.daily_pnl_pct_from_positions(acct, qts) == pytest.approx(-160 / 990 * 100)
        r = run(queue(intent("MSFT")), acct=acct, qts=qts, max_daily_loss_pct=2.0)
        assert only(r).passed
        assert r.limits["daily_pnl_pct"] == pytest.approx(-1.0)
        assert r.limits["daily_pnl_source"] == "portfolio_previous_close"

    def test_realized_loss_from_a_position_sold_today_counts(self):
        # Nothing held any more (sold at a loss today): positions say 0%, the portfolio says -3%.
        acct = self._acct("970", equity_previous_close="1000")
        r = run(queue(intent("MSFT")), acct=acct, qts={"MSFT": Q()}, max_daily_loss_pct=2.0)
        assert only(r).reasons == [ap.DAILY_LOSS_LIMIT] and r.limits["daily_pnl_source"] == "portfolio_previous_close"

    def test_portfolio_basis_needs_no_positions(self):
        acct = ap.AccountState.from_mcp({"data": {"total_value": "1000", "equity_previous_close": "1000"}}, None)
        assert ap.daily_pnl(acct, {}) == (0.0, ap.DAILY_PNL_FROM_PORTFOLIO)

    def test_fallback_to_positions_when_field_absent(self):
        acct = self._acct("1000", ("AAPL", 2, 2))
        pct, src = ap.daily_pnl(acct, {"AAPL": Q(last=95.0, prev=100.0)})
        assert src == ap.DAILY_PNL_FROM_POSITIONS and pct == pytest.approx(-1.0)
        r = run(queue(intent("MSFT")), acct=acct, qts={"AAPL": Q(last=95.0, prev=100.0), "MSFT": Q()},
                max_daily_loss_pct=2.0)
        assert only(r).passed and r.limits["daily_pnl_source"] == "positions_vs_previous_close"

    @pytest.mark.parametrize("prev", ["0", "1e-13", "-5"])
    def test_degenerate_previous_close_falls_back(self, prev):
        acct = self._acct("1000", ("AAPL", 2, 2), equity_previous_close=prev)
        assert ap.daily_pnl(acct, {"AAPL": Q(last=95.0, prev=100.0)}) == (
            pytest.approx(-1.0), ap.DAILY_PNL_FROM_POSITIONS)
        assert ap.daily_pnl(acct, {}) == (None, None)            # fallback unmeasurable too

    def test_no_total_value_falls_back_and_is_unmeasurable(self):
        acct = ap.AccountState.from_mcp({"data": {"equity_previous_close": "1000"}}, positions(("AAPL", 1, 1)))
        assert ap.daily_pnl(acct, {"AAPL": Q()}) == (None, None)

    def test_unmeasurable_still_vetoes_and_source_is_none(self):
        acct = self._acct("1000", ("AAPL", 2, 2))
        r = run(queue(intent("MSFT")), acct=acct, qts={"AAPL": Q(prev=None), "MSFT": Q()}, max_daily_loss_pct=2.0)
        assert only(r).reasons == [ap.DAILY_LOSS_UNAVAILABLE]
        assert r.limits["daily_pnl_pct"] is None and r.limits["daily_pnl_source"] is None


class TestUnpricedOpenOrders:
    def test_offenders_named_and_every_buy_still_vetoed(self):
        oo = ap.read_open_orders(orders_page(
            order_row("ZZZ", typ="market", price=None),           # no limit, no quote, no stated price
            order_row(symbol=None, id="ord-7"),                   # no symbol -> order id
            order_row(symbol=None, id=None),                      # nothing -> "unknown"
            order_row("MSFT")))                                   # priced: not listed
        r = run(queue(intent("AAPL")), qts={"AAPL": Q(), "MSFT": Q()}, open_orders=oo)
        assert only(r).reasons == [ap.OPEN_ORDERS_UNAVAILABLE]
        assert r.limits["open_orders_unpriced"] == ["ZZZ", "ord-7", "unknown"]

    def test_empty_when_all_priced_none_when_off_or_unreadable(self):
        r = run(queue(intent("AAPL")), open_orders=ap.read_open_orders(orders_page(order_row("MSFT"))))
        assert r.limits["open_orders_unpriced"] == []
        assert run(queue(intent("AAPL"))).limits["open_orders_unpriced"] is None
        assert run(queue(intent("AAPL")), open_orders=ap.OpenOrdersRead((), False)).limits[
            "open_orders_unpriced"] is None


def test_max_drift_help_says_the_drift_veto_always_applies(capsys):
    with pytest.raises(SystemExit):
        ap.main(["--help"])
    out = " ".join(capsys.readouterr().out.split())
    assert "with no parseable buy zone" not in out
    assert "recorded only, never a veto" in out


class TestDailyPnlIntraday:
    """Per-position estimate split by Robinhood's ``intraday_quantity`` (the MCP's
    ``get_portfolio`` has no previous-close equity, so this is what runs)."""

    @staticmethod
    def _acct(*rows, total="1000"):
        out = []
        for sym, qty, avg, intraday, intraday_avg in rows:
            r = {"symbol": sym, "quantity": str(qty), "shares_available_for_sells": str(qty),
                 "average_buy_price": str(avg)}
            if intraday is not None:
                r["intraday_quantity"] = str(intraday)
            if intraday_avg is not None:
                r["intraday_average_buy_price"] = str(intraday_avg)
            out.append(r)
        return ap.AccountState.from_mcp(portfolio(total=total), {"data": {"positions": out}})

    def test_intraday_fields_parsed_none_when_absent(self):
        h = self._acct(("A", 3, 10, 1, 11)).positions["A"]
        assert (h.intraday_qty, h.intraday_avg_cost) == (1.0, 11.0)
        h = self._acct(("A", 3, 10, None, None)).positions["A"]
        assert (h.intraday_qty, h.intraday_avg_cost) == (None, None)
        assert self._acct(("A", 3, 10, 0, None)).positions["A"].intraday_qty == 0.0   # a real 0

    def test_bought_entirely_today_marked_at_its_cost(self):
        acct = self._acct(("NEW", 10, 105, 10, None))
        qts = {"NEW": Q(last=103.0, prev=100.0)}
        assert ap.daily_pnl_pct_from_positions(acct, qts) == pytest.approx(10 * -2 / 1000 * 100)   # -2/share
        assert ap.daily_pnl(acct, qts) == (pytest.approx(-2.0), ap.DAILY_PNL_FROM_POSITIONS)

    def test_mixed_position_with_intraday_avg(self):
        # 6 overnight (prev 100 → last 103: +3) + 4 bought today at 106 (−3)
        acct = self._acct(("MIX", 10, 101.8, 4, 106))
        qts = {"MIX": Q(last=103.0, prev=100.0)}
        assert ap.daily_pnl_pct_from_positions(acct, qts) == pytest.approx((6 * 3 + 4 * -3) / 1000 * 100)

    @pytest.mark.parametrize("avg,prev,cost", [(104.0, 100.0, 104.0),     # avg higher
                                               (98.0, 100.0, 100.0)])     # prev close higher
    def test_mixed_without_intraday_avg_uses_the_higher_basis(self, avg, prev, cost):
        acct = self._acct(("MIX", 10, avg, 4, None))
        qts = {"MIX": Q(last=103.0, prev=prev)}
        expected = (6 * (103.0 - prev) + 4 * (103.0 - cost)) / 1000 * 100
        assert ap.daily_pnl_pct_from_positions(acct, qts) == pytest.approx(expected)

    def test_intraday_quantity_missing_keeps_the_old_estimate_and_is_flagged(self):
        acct = self._acct(("AAPL", 2, 50, None, None), ("F", 10, 11, 0, None))
        qts = {"AAPL": Q(last=95.0, prev=100.0), "F": Q(last=12.0, prev=11.5), "MSFT": Q()}
        assert ap.daily_pnl_pct_from_positions(acct, qts) == pytest.approx((2 * -5 + 10 * 0.5) / 1000 * 100)
        r = run(queue(intent("MSFT")), acct=acct, qts=qts, max_daily_loss_pct=2.0)
        assert r.limits["daily_pnl_intraday_known"] is False
        assert r.limits["daily_pnl_source"] == ap.DAILY_PNL_FROM_POSITIONS

    def test_flag_true_when_every_position_reports_it_none_when_not_measured(self):
        acct = self._acct(("AAPL", 2, 50, 0, None))
        qts = {"AAPL": Q(), "MSFT": Q()}
        assert run(queue(intent("MSFT")), acct=acct, qts=qts,
                   max_daily_loss_pct=2.0).limits["daily_pnl_intraday_known"] is True
        r = run(queue(intent("MSFT")), acct=acct, qts={"AAPL": Q(last=None), "MSFT": Q()}, max_daily_loss_pct=2.0)
        assert r.limits["daily_pnl_intraday_known"] is None and only(r).reasons == [ap.DAILY_LOSS_UNAVAILABLE]
        p = portfolio(total="1000")
        p["data"]["equity_previous_close"] = "1000"
        r2 = run(queue(intent("MSFT")), acct=ap.AccountState.from_mcp(p, positions()), qts={"MSFT": Q()},
                 max_daily_loss_pct=2.0)
        assert r2.limits["daily_pnl_source"] == ap.DAILY_PNL_FROM_PORTFOLIO
        assert r2.limits["daily_pnl_intraday_known"] is None

    @pytest.mark.parametrize("intraday", [-1, 11])
    def test_impossible_intraday_quantity_is_unmeasurable(self, intraday):
        acct = self._acct(("BAD", 10, 100, intraday, None))
        qts = {"BAD": Q(), "MSFT": Q()}
        assert ap.daily_pnl_pct_from_positions(acct, qts) is None
        r = run(queue(intent("MSFT")), acct=acct, qts=qts, max_daily_loss_pct=2.0)
        assert only(r).reasons == [ap.DAILY_LOSS_UNAVAILABLE]

    def test_missing_cost_for_todays_shares_is_unmeasurable(self):
        row = {"symbol": "NEW", "quantity": "10", "shares_available_for_sells": "10", "intraday_quantity": "10"}
        acct = ap.AccountState.from_mcp(portfolio(), {"data": {"positions": [row]}})
        assert ap.daily_pnl_pct_from_positions(acct, {"NEW": Q()}) is None

    def test_whole_position_today_needs_no_previous_close(self):
        acct = self._acct(("IPO", 10, 105, 10, None))
        assert ap.daily_pnl_pct_from_positions(acct, {"IPO": Q(last=103.0, prev=None)}) == pytest.approx(-2.0)
