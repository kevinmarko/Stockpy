"""tests/test_strategy_forward_test.py

Paper forward-test sleeves (``execution/forward_test_sleeves.py``): every
variant of the SPY timing strategies paper-traded as its own sleeve.

* the adapters' ``return_positions`` series ARE the backtest's positions
  (bit-identical returns), and the variant list matches the adapters;
* targets are lookahead-free (future bars / today's partial bar change nothing);
* sizing, rebalance band, flips, shorts, the gross cap;
* run_forward_tests against a real in-memory paper ledger: gates, orders,
  once per session, one failing sleeve, short fills, bridge exclusion;
* the main pipeline's risk context and the freeze count ignore sleeves;
* the Report Card groups sleeves under their Pilot; the read helper.
"""
from __future__ import annotations

import asyncio
import json
import math
from datetime import datetime, timezone
from typing import Any, Dict, List

import numpy as np
import pandas as pd
import pytest

import execution.forward_test_sleeves as fwd
from execution.forward_test_ids import (
    FORWARD_TEST_VARIANTS,
    all_sleeves,
    is_forward_test_strategy,
    sleeve_id,
    sleeve_label,
)
from settings import settings


def _spy(n: int = 1200, seed: int = 7, end: str = "2026-11-20") -> pd.Series:
    rng = np.random.RandomState(seed)
    idx = pd.bdate_range(end=pd.Timestamp(end), periods=n)
    return pd.Series(100 * np.exp(np.cumsum(rng.normal(0.0003, 0.011, n))), index=idx, name="Close")


# ---------------------------------------------------------------------------
# Ids
# ---------------------------------------------------------------------------

def test_sleeve_ids_round_trip_and_fit_the_columns():
    for sid, key, variant in all_sleeves():
        assert len(sid) <= 50
        assert is_forward_test_strategy(sid)
        assert sleeve_label(sid) == sid.split("/")[0]
    for other in ("main_pipeline", "Manual Trade", "untagged", None, "", "macd-trend", "x/y", 5):
        assert not is_forward_test_strategy(other)
    with pytest.raises(ValueError):
        sleeve_id("not-a-label", "V")
    with pytest.raises(ValueError):
        sleeve_id("macd-trend", "a/b")


# ---------------------------------------------------------------------------
# One code path with the backtest
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("strat", fwd.FORWARD_TEST_STRATEGIES, ids=lambda s: s.key)
def test_positions_are_the_backtest_positions(strat):
    import scripts.refresh_validations as rv

    spy = _spy()
    adapter = getattr(rv, strat.adapter)
    assert rv.STRATEGY_REGISTRY[strat.key][0] is adapter
    _X, y, pre = adapter(spy.copy())
    pos = adapter(spy.copy(), return_positions=True)
    assert sorted(pos) == sorted(pre) == sorted(strat.variants)
    daily_ret = spy.pct_change()
    for v in strat.variants:
        if strat.key == "timeseries_momentum":
            rebuilt = (pos[v].shift(1) * y).fillna(0.0)
        else:
            full = pos[v].reindex(spy.index)
            rebuilt = (full.shift(1) * daily_ret).fillna(0.0).loc[pre[v].index]
            # The adapter shifts the full-index series; reindexing the valid
            # slice loses only the bar before the valid index, where the
            # backtest return is its first (warm-up) value.
            rebuilt.iloc[0] = pre[v].iloc[0]
        pd.testing.assert_series_equal(rebuilt, pre[v], check_exact=True, check_names=False)


def test_variant_registry_matches_every_adapter():
    import scripts.refresh_validations as rv

    for strat in fwd.FORWARD_TEST_STRATEGIES:
        _X, _y, pre = getattr(rv, strat.adapter)(_spy())
        assert tuple(pre) == FORWARD_TEST_VARIANTS[strat.key], strat.key


# ---------------------------------------------------------------------------
# Targets: lookahead-free
# ---------------------------------------------------------------------------

def test_completed_closes_drop_today_and_later():
    spy = _spy(end="2026-11-24")
    bars = pd.DataFrame({"Close": spy})
    closes = fwd.completed_closes(bars, pd.Timestamp("2026-11-23").date())
    assert closes.index[-1] == pd.Timestamp("2026-11-20")
    assert fwd.completed_closes(None, pd.Timestamp("2026-11-23").date()).empty


def test_targets_ignore_future_and_partial_bars():
    spy = _spy(end="2026-11-24")
    session = pd.Timestamp("2026-11-23").date()
    base = fwd.target_exposures(fwd.completed_closes(pd.DataFrame({"Close": spy}), session))
    mutated = spy.copy()
    mutated[mutated.index >= pd.Timestamp("2026-11-23")] *= 3.0  # today's partial + a future bar
    out = fwd.target_exposures(fwd.completed_closes(pd.DataFrame({"Close": mutated}), session))
    assert [(t.strategy_id, t.exposure, t.as_of) for t in base] == \
        [(t.strategy_id, t.exposure, t.as_of) for t in out]
    assert {t.as_of for t in base} == {"2026-11-20"}
    assert all(math.isfinite(t.exposure) for t in base), [(t.strategy_id, t.reason) for t in base]


def test_short_history_gives_nan_with_a_reason_never_zero():
    targets = fwd.target_exposures(_spy(n=150))
    assert targets and all(math.isnan(t.exposure) and t.reason for t in targets)
    assert all(math.isnan(t.exposure) and t.reason for t in fwd.target_exposures(pd.Series(dtype=float)))


def test_one_failing_adapter_leaves_the_others():
    import scripts.refresh_validations as rv

    class _Adapters:
        def __getattr__(self, name):
            if name == "_build_macd_adapter":
                def _boom(*a, **k):
                    raise RuntimeError("boom")
                return _boom
            return getattr(rv, name)

    targets = fwd.target_exposures(_spy(), adapters=_Adapters())
    macd = [t for t in targets if t.strategy == "macd_trend"]
    assert macd and all(math.isnan(t.exposure) and "failed" in t.reason for t in macd)
    assert any(math.isfinite(t.exposure) for t in targets if t.strategy != "macd_trend")


# ---------------------------------------------------------------------------
# Planning (pure)
# ---------------------------------------------------------------------------

def _t(exposure: float) -> fwd.SleeveTarget:
    return fwd.SleeveTarget("macd-trend/MACD_LongShort", "macd_trend", "MACD_LongShort", exposure, "2026-11-20")


def test_plan_sizes_from_sleeve_equity():
    st = fwd.SleeveState(realized_pnl=100.0)
    plan = fwd.plan_sleeve(_t(0.5), st, price=500.0, sleeve_cash=2000.0, band=0.1)
    assert plan.sleeve_equity == 2100.0
    assert plan.target_qty == pytest.approx(2.1)
    [o] = plan.orders
    assert (o.side, o.qty, o.allow_short, o.closing) == ("buy", 2.1, False, False)


def test_plan_band_flat_and_flip():
    held = fwd.SleeveState(held_qty=4.0, unrealized_pl=0.0)
    within = fwd.plan_sleeve(_t(1.05), held, price=500.0, sleeve_cash=2000.0, band=0.1)
    assert within.orders == [] and within.skip == "within rebalance band"
    flat = fwd.plan_sleeve(_t(0.0), held, price=500.0, sleeve_cash=2000.0, band=0.9)
    assert [(o.side, o.qty, o.closing) for o in flat.orders] == [("sell", 4.0, True)]
    flip = fwd.plan_sleeve(_t(-1.0), held, price=500.0, sleeve_cash=2000.0, band=0.9)
    assert [(o.side, o.qty, o.closing, o.allow_short) for o in flip.orders] == [
        ("sell", 4.0, True, False), ("sell", 4.0, False, True)]


def test_plan_never_trades_an_unmeasured_target():
    plan = fwd.plan_sleeve(_t(float("nan")), fwd.SleeveState(held_qty=3.0),
                           price=500.0, sleeve_cash=2000.0, band=0.1)
    assert plan.orders == [] and plan.skip
    assert fwd.plan_sleeve(_t(1.0), fwd.SleeveState(), price=float("nan"),
                           sleeve_cash=2000.0, band=0.1).orders == []
    est = fwd.plan_sleeve(_t(0.0), fwd.SleeveState(held_qty=3.0, mark_is_estimated=True),
                          price=500.0, sleeve_cash=2000.0, band=0.1)
    assert est.orders == [] and "estimated" in est.skip


def test_gross_cap_drops_new_exposure_but_never_a_close():
    a = fwd.SleevePlan("a", 2000.0, 4.0, [fwd.PlannedOrder("a", "buy", 4.0, False, False, 4.0)])
    b = fwd.SleevePlan("b", 2000.0, 4.0, [fwd.PlannedOrder("b", "buy", 4.0, False, False, 4.0)])
    c = fwd.SleevePlan("c", 2000.0, 0.0, [fwd.PlannedOrder("c", "sell", 2.0, False, True, 0.0)])
    fwd.apply_gross_cap([a, b, c], current_gross=1000.0, cap=3100.0, price=500.0)
    assert len(a.orders) == 1 and b.orders == [] and "gross cap" in b.skip and len(c.orders) == 1


# ---------------------------------------------------------------------------
# Against a real in-memory paper ledger
# ---------------------------------------------------------------------------

class _FakeBroker:
    """FMPPaperBroker's ledger path with a fixed fill price (no quotes)."""

    def __init__(self, price: float = 500.0, fail_symbol_sid: str = "", quote="fill"):
        from data.paper_account_store import PaperAccountStore

        # The live quote sleeves are sized at: the fill price by default,
        # None for "no live quote", or an explicit number.
        self.quote = price if quote == "fill" else quote

        self.store = PaperAccountStore("sqlite:///:memory:")
        self.price = price
        self.fail = fail_symbol_sid
        self.submitted: List[Any] = []

    async def get_live_quote_price(self, symbol):
        return self.quote

    async def get_open_positions(self):
        return self.store.get_open_positions()

    async def get_account(self):
        return self.store.get_account()

    async def submit_order(self, intent):
        from execution.broker_base import OrderResult, OrderStatus
        from execution.fmp_paper_broker import _short_kwargs

        self.submitted.append(intent)
        if intent.strategy_id == self.fail:
            raise RuntimeError("broker down for this sleeve")
        ok = self.store.apply_fill(
            client_order_id=intent.client_order_id, symbol=intent.symbol,
            side=intent.side.value, qty=intent.qty, fill_price=self.price,
            strategy_id=intent.strategy_id, **_short_kwargs(intent, self.price))
        return OrderResult(intent.client_order_id, "b1",
                           OrderStatus.FILLED if ok else OrderStatus.REJECTED,
                           filled_qty=intent.qty if ok else 0.0, filled_avg_price=self.price)


@pytest.fixture
def paper_env(monkeypatch):
    monkeypatch.setattr(settings, "FORWARD_TEST_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "ADVISORY_ONLY", False, raising=False)
    monkeypatch.setattr(settings, "PAPER_TRADING", True, raising=False)
    monkeypatch.setattr(settings, "FORWARD_TEST_SLEEVE_CASH", 2000.0, raising=False)
    monkeypatch.setattr(settings, "FORWARD_TEST_MAX_ACCOUNT_FRACTION", 0.30, raising=False)
    monkeypatch.setattr(settings, "FORWARD_TEST_REBALANCE_BAND", 0.10, raising=False)
    monkeypatch.setattr(settings, "MAX_ORDER_RATE_PER_MIN", 100, raising=False)
    # The risk gate reads the real clock (run_forward_tests' market_open is
    # injected, the gate's is not): without this the order tests fail outside RTH.
    monkeypatch.setattr(settings, "RISK_GATE_ENFORCE_MARKET_HOURS", False, raising=False)
    monkeypatch.setattr("execution.broker_selection.resolve_broker_backend", lambda: "fmp_paper")
    monkeypatch.setattr("execution.kill_switch.GlobalKillSwitch.is_active",
                        lambda self, *a, **k: False, raising=False)


# Wall-clock: the ledger stamps orders with the real time, and the
# once-per-session check compares against this session's bounds. Market hours
# are forced open; the SPY bars end before any real "today".
NOW = datetime.now(timezone.utc)


def _macro():
    from dto_models import MacroEconomicDTO

    return MacroEconomicDTO(yield_curve_10y_2y=0.5, high_yield_oas=3.5, inflation_rate=2.0)


def _run(broker, *, bars=None, **kw) -> fwd.ForwardTestReport:
    spy = _spy(end="2026-11-20")
    return asyncio.run(fwd.run_forward_tests(
        bars_by_symbol=bars if bars is not None else {"SPY": pd.DataFrame({"Close": spy})},
        macro_dto=_macro(), now=NOW, broker=broker, fetch_history=None,
        market_open=lambda _n: True, **kw))


def _expected_orders() -> Dict[str, float]:
    closes = _spy(end="2026-11-20")
    return {t.strategy_id: t.exposure for t in fwd.target_exposures(closes)}


def test_run_trades_each_measured_sleeve_once_per_session(paper_env):
    broker = _FakeBroker()
    report = _run(broker)
    assert report.ran, report.reason
    exp = _expected_orders()
    # Sized at the live quote (the price the broker fills at), not the last
    # completed close; the close is reported separately as signal_close.
    px = broker.quote
    assert report.price == pytest.approx(px)
    assert report.signal_close == pytest.approx(float(_spy(end="2026-11-20").iloc[-1]))
    traded = {i.strategy_id for i in broker.submitted}
    assert traded == {sid for sid, e in exp.items() if e != 0}
    positions = {p.strategy_id: p.qty for p in broker.store.get_open_positions()}
    for sid in traded:
        assert positions[sid] == pytest.approx(math.trunc(exp[sid] * 2000.0 / px * 1e6) / 1e6)
    assert all(is_forward_test_strategy(s) for s in positions)
    # Second run in the same session: nothing more.
    n = len(broker.submitted)
    again = _run(broker)
    assert again.ran and len(broker.submitted) == n
    assert {s["skip"] for s in again.sleeves if s["strategy_id"] in traded} == {"already traded this session"}


def test_negative_exposure_opens_a_collateralised_short(paper_env):
    broker = _FakeBroker()
    _run(broker)
    shorts = [p for p in broker.store.get_open_positions() if p.qty < 0]
    exp = _expected_orders()
    assert {p.strategy_id for p in shorts} == {s for s, e in exp.items() if e < 0}
    assert all(i.allow_short for i in broker.submitted if i.side.value == "sell")


def test_one_failing_sleeve_does_not_stop_the_others(paper_env):
    exp = _expected_orders()
    victim = next(s for s, e in exp.items() if e > 0)
    broker = _FakeBroker(fail_symbol_sid=victim)
    report = _run(broker)
    row = next(s for s in report.sleeves if s["strategy_id"] == victim)
    assert row["orders"] and row["orders"][0]["status"] in ("error", "rejected")
    assert len({p.strategy_id for p in broker.store.get_open_positions()}) >= 2


@pytest.mark.parametrize("setting,value,needle", [
    ("FORWARD_TEST_ENABLED", False, "FORWARD_TEST_ENABLED"),
    ("ADVISORY_ONLY", True, "ADVISORY_ONLY"),
])
def test_gates_place_nothing(paper_env, monkeypatch, setting, value, needle):
    monkeypatch.setattr(settings, setting, value, raising=False)
    broker = _FakeBroker()
    report = _run(broker)
    assert not report.ran and needle in report.reason and broker.submitted == []


def test_going_live_and_closed_market_place_nothing(paper_env, monkeypatch):
    broker = _FakeBroker()
    monkeypatch.setattr("execution.broker_selection.resolve_broker_backend", lambda: None)
    assert "going live" in _run(broker).reason and broker.submitted == []
    monkeypatch.setattr("execution.broker_selection.resolve_broker_backend", lambda: "fmp_paper")
    spy = _spy(end="2026-11-20")
    report = asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": spy})}, macro_dto=_macro(), now=NOW,
        broker=broker, fetch_history=None, market_open=lambda _n: False))
    assert report.reason == "US market closed" and broker.submitted == []


def test_too_little_history_tops_up_once_then_never_guesses(paper_env):
    broker = _FakeBroker()
    calls = []
    short = pd.DataFrame({"Close": _spy(n=100, end="2026-11-20")})

    def _fetch():
        calls.append(1)
        return short

    report = asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": short}, macro_dto=_macro(), now=NOW, broker=broker,
        fetch_history=_fetch, market_open=lambda _n: True))
    assert calls == [1] and broker.submitted == []
    assert all(s["exposure"] is None and s["target_reason"] for s in report.sleeves)


def test_sleeve_trades_never_reach_the_transactions_ledger(paper_env, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_TRADES_BRIDGE_TO_TRANSACTIONS_ENABLED", True, raising=False)
    from data.paper_account_store import PaperAccountStore

    store = PaperAccountStore("sqlite:///:memory:")
    sid = "macd-trend/MACD_LongOnly"
    assert store.apply_fill(client_order_id="o1", symbol="SPY", side="buy", qty=2.0,
                            fill_price=500.0, strategy_id=sid)
    assert store.apply_fill(client_order_id="o2", symbol="SPY", side="sell", qty=2.0,
                            fill_price=510.0, strategy_id=sid)
    [trade] = store.get_full_closed_trades()
    assert trade["strategy_id"] == sid
    assert trade.get("bridge_status") != "bridged"
    if store._transactions_store is not None:
        assert store._transactions_store.closed_trades_df().empty
    stats = store.closed_trade_stats_by_strategy([sid])
    assert stats[sid]["n"] == 1 and stats[sid]["wins"] == 1 and stats[sid]["realized_pnl"] > 0


def test_main_pipeline_risk_context_excludes_sleeves():
    import inspect as _inspect

    import main_orchestrator

    src = _inspect.getsource(main_orchestrator._execute_broker_orders)
    assert "open_positions=[p for p in open_pos if not is_forward_test_strategy(p.strategy_id)]" in src


def test_freeze_count_ignores_sleeves():
    from scripts.feature_freeze_status import pipeline_owned

    trades = [{"strategy_id": "main_pipeline", "trade_id": 1},
              {"strategy_id": "macd-trend/MACD_LongOnly", "trade_id": 2}]
    counted, _excluded = pipeline_owned(trades)
    assert [t["trade_id"] for t in counted] == [1]


def test_targets_file_round_trips_through_the_read_helper(paper_env, tmp_path):
    from pilots.forward_tests import forward_test_rows

    broker = _FakeBroker()
    report = _run(broker)
    fwd.write_targets_file(report, tmp_path)
    data = forward_test_rows(output_dir=tmp_path, store=broker.store)
    assert data["targets_available"] and data["ledger_error"] is None
    assert len(data["sleeves"]) == len(all_sleeves())
    json.dumps(data, allow_nan=False)
    traded = {i.strategy_id for i in broker.submitted}
    for row in data["sleeves"]:
        if row["strategy_id"] in traded:
            assert row["held_qty"] and row["last_orders"]
    assert {r["pilot_id"] for r in data["sleeves"]} >= {"macd-trend", "dip-buyer", None}


def test_read_helper_without_targets_or_ledger_is_honest(tmp_path):
    from pilots.forward_tests import forward_test_rows

    class _Broken:
        def open_positions_by_strategy(self, ids):
            raise RuntimeError("db down")

    data = forward_test_rows(output_dir=tmp_path, store=_Broken())
    assert data["targets_available"] is False and data["ledger_error"]
    assert all(r["held_qty"] is None and r["target_exposure"] is None for r in data["sleeves"])


def test_report_card_groups_sleeves_under_their_pilot():
    from pilots.strategy_report_card import _normalize_strategy_id

    assert _normalize_strategy_id("macd-trend/MACD_LongOnly") == "macd-trend"
    assert _normalize_strategy_id("aroon_trend/Aroon_Trend_Gated") == "aroon_trend"
    assert _normalize_strategy_id("main_pipeline") == "main_pipeline"


def test_step_skips_a_synthetic_cycle(monkeypatch):
    from pipeline.production_steps import StrategyForwardTestStep

    called = []

    async def _never(**k):
        called.append(k)

    monkeypatch.setattr(fwd, "run_forward_tests", _never)

    class _Ctx:
        context_extras = {"data_is_synthetic": True}
        tech_raw: Dict[str, Any] = {}
        macro_dto = None
        force_account = False

    asyncio.run(StrategyForwardTestStep().run(_Ctx()))
    assert called == []


# ---------------------------------------------------------------------------
# 2026-11-23: sleeves size at the live quote the broker fills at
# ---------------------------------------------------------------------------

def test_sleeves_size_at_the_live_quote_not_the_stale_close(paper_env):
    close = float(_spy(end="2026-11-20").iloc[-1])
    live = close * 1.07  # the market moved since the last completed close
    broker = _FakeBroker(price=live)
    report = _run(broker)
    assert report.ran, report.reason
    assert report.price == pytest.approx(live)
    assert report.signal_close == pytest.approx(close)
    assert report.price != pytest.approx(close)
    exp = _expected_orders()
    positions = {p.strategy_id: p.qty for p in broker.store.get_open_positions()}
    assert positions
    for sid, qty in positions.items():
        assert qty == pytest.approx(math.trunc(exp[sid] * 2000.0 / live * 1e6) / 1e6)


def test_no_live_quote_skips_every_sleeve_and_never_uses_the_stale_close(paper_env):
    for quote in (None, float("nan"), 0.0):
        broker = _FakeBroker(quote=quote)
        report = _run(broker)
        assert report.ran
        assert broker.submitted == []
        assert report.price is None and report.signal_close is not None
        assert report.sleeves
        assert {s["skip"] for s in report.sleeves} == {"no live SPY quote"}


def test_broker_without_a_quote_method_places_nothing(paper_env):
    class _NoQuote(_FakeBroker):
        get_live_quote_price = None

    broker = _NoQuote()
    report = _run(broker)
    assert broker.submitted == []
    assert {s["skip"] for s in report.sleeves} == {"no live SPY quote"}


def test_fmp_broker_live_quote_is_fresh_valid_or_none(monkeypatch):
    import time as _time
    from execution import fmp_paper_broker as fpb

    broker = fpb.FMPPaperBroker.__new__(fpb.FMPPaperBroker)
    monkeypatch.setattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900, raising=False)
    now = int(_time.time())

    def _with(resp):
        monkeypatch.setattr(fpb.fmp_client, "quote", lambda sym: resp)
        return asyncio.run(broker.get_live_quote_price("SPY"))

    assert _with([{"price": 612.5, "timestamp": now}]) == pytest.approx(612.5)
    assert _with([{"price": 612.5, "timestamp": now - 5000}]) is None      # stale
    assert _with([{"price": 612.5}]) is None                                # unknown age
    assert _with([{"price": 0.0, "timestamp": now}]) is None
    assert _with([{"price": float("nan"), "timestamp": now}]) is None
    assert _with([]) is None
    assert _with(None) is None
