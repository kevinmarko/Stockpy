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
from pathlib import Path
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
from tests._repo_walk import iter_repo_files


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

    def __init__(self, price: float = 500.0, fail_symbol_sid: str = "",
                 reject_short_opens: bool = False, store: Any = None, quote="fill"):
        from data.paper_account_store import PaperAccountStore

        # The live quote sleeves are sized at: the fill price by default,
        # None for "no live quote", or an explicit number.
        self.quote = price if quote == "fill" else quote

        # A file DB, not :memory:: the runner reads the store from worker
        # threads, and each thread would get its own empty in-memory DB.
        import tempfile

        self.store = store if store is not None else PaperAccountStore(
            f"sqlite:///{tempfile.mkdtemp(prefix='fwd_test_')}/paper.db")
        self.price = price
        self.fail = fail_symbol_sid
        self.reject_short_opens = reject_short_opens
        self.submitted: List[Any] = []

    async def get_live_quote_price(self, symbol):
        return self.quote

    async def get_open_positions(self):
        # Marked at the fixed fill price (offline the store would value them
        # at cost, mark_is_estimated=True, and the planner would skip them).
        import dataclasses

        return [dataclasses.replace(
                    p, market_value=p.qty * self.price,
                    unrealized_pl=(self.price - p.avg_entry_price) * p.qty,
                    mark_is_estimated=False)
                for p in self.store.get_open_positions()]

    async def get_account(self):
        # Marked like get_open_positions (every position priced): offline the
        # store would flag the whole book unpriced (execution/unpriced_marks.py).
        import dataclasses

        return dataclasses.replace(self.store.get_account(), mark_is_estimated=False,
                                   unpriced_value=0.0, unpriced_symbols=(),
                                   unpriced_has_short=False)

    async def submit_order(self, intent):
        from execution.broker_base import OrderResult, OrderStatus
        from execution.fmp_paper_broker import _short_kwargs

        self.submitted.append(intent)
        if intent.strategy_id == self.fail:
            raise RuntimeError("broker down for this sleeve")
        if self.reject_short_opens and intent.allow_short:
            return OrderResult(intent.client_order_id, None, OrderStatus.REJECTED,
                               error_message="insufficient collateral (test)")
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
    # The real PreTradeRiskGate's market-hours check stays ON (its default):
    # it judges RiskContext.timestamp, which run_forward_tests sets from the
    # injected ``now`` -- the fixed in-RTH NOW below -- so the order tests are
    # wall-clock-free without disabling the gate. (Before #1296 NOW was
    # datetime.now(): run_forward_tests' own market_open was injected but the
    # gate's was not, and every order was rejected "market closed" outside
    # 09:30-16:00 ET.) Pin the setting so an operator .env can't flip it.
    monkeypatch.setattr(settings, "RISK_GATE_ENFORCE_MARKET_HOURS", True, raising=False)
    monkeypatch.setattr("execution.broker_selection.resolve_broker_backend", lambda: "fmp_paper")
    monkeypatch.setattr("execution.kill_switch.GlobalKillSwitch.is_active",
                        lambda self, *a, **k: False, raising=False)
    # The ledger stamps orders with its own clock and the once-per-session
    # check compares them with NOW's session: pin both to NOW.
    import data.paper_account_store as pas

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW if tz is not None else NOW.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return NOW.replace(tzinfo=None)

    monkeypatch.setattr(pas, "datetime", _Frozen)
    fwd._TOPUP_CACHE.clear()
    yield
    fwd._TOPUP_CACHE.clear()


# A fixed regular-hours instant (Mon 2026-11-23 10:00 ET), after the last SPY
# bar (Fri 2026-11-20): the real risk gate's market_hours_check reads it, so
# the order tests pass at any wall-clock time.
NOW = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)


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
    assert "open_positions=main_pipeline_risk_positions(open_pos)" in src
    from types import SimpleNamespace

    from execution.module_sleeve_ids import main_pipeline_risk_positions

    book = [SimpleNamespace(strategy_id=s) for s in
            ("main_pipeline", "macd-trend/MACD_LongOnly", "rulearm/s2_atr_stop/B", None)]
    assert [p.strategy_id for p in main_pipeline_risk_positions(book)] == ["main_pipeline", None]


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
    assert data["skipped_risk_checks"] == ["hmm_regime", "macro_kill_switch"]


def test_read_helper_without_targets_or_ledger_is_honest(tmp_path):
    from pilots.forward_tests import forward_test_rows

    class _Broken:
        def open_positions_by_strategy(self, ids):
            raise RuntimeError("db down")

    data = forward_test_rows(output_dir=tmp_path, store=_Broken())
    assert data["targets_available"] is False and data["ledger_error"]
    assert data["skipped_risk_checks"] is None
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


# ---------------------------------------------------------------------------
# fix-sleeve-short-risk-gate (2026-11-23)
# ---------------------------------------------------------------------------

def test_fixed_now_is_in_regular_hours():
    from execution.risk_gate import PreTradeRiskGate, RiskContext
    from execution.broker_base import OrderIntent, OrderSide

    intent = OrderIntent(strategy_id="x", symbol="SPY", side=OrderSide.BUY, qty=1)
    gate = PreTradeRiskGate(enforce_market_hours=True)
    assert gate.market_hours_check(intent, RiskContext(timestamp=NOW)).passed


def test_off_target_side():
    assert fwd.off_target_side(-2.0, 0.0) and fwd.off_target_side(2.0, 0.0)
    # Opposite side is not a retry: only a half-failed flip (flat) is.
    assert not fwd.off_target_side(-2.0, 1.0) and not fwd.off_target_side(2.0, -1.0)
    assert not fwd.off_target_side(2.0, 1.0) and not fwd.off_target_side(-2.0, -3.0)
    assert not fwd.off_target_side(0.0, 1.0) and not fwd.off_target_side(float("nan"), 0.0)


def test_flip_whose_open_was_rejected_retries_this_session(paper_env):
    """A flip's close fills and its short open is rejected: the sleeve is flat
    with a short target. It must retry this session, not sit flat."""
    # Two bars earlier, MACD_LongShort is short on this synthetic series.
    spy = _spy(end="2026-11-20").iloc[:-2]
    bars = {"SPY": pd.DataFrame({"Close": spy})}
    exp = {t.strategy_id: t.exposure for t in fwd.target_exposures(spy)}
    victim = next(s for s, e in exp.items() if e < 0)
    drifter = next(s for s, e in exp.items() if e > 0)
    broker = _FakeBroker(reject_short_opens=True)
    # The victim starts long (from an earlier session), so its plan is a flip.
    _yesterday_fill(broker.store, client_order_id="seed", symbol="SPY", side="buy",
                    qty=1.0, fill_price=500.0, strategy_id=victim)
    first = _run(broker, bars=bars)
    assert first.ran, first.reason
    row = next(s for s in first.sleeves if s["strategy_id"] == victim)
    assert [o["status"] for o in row["orders"]] == ["filled", "rejected"], row["skip"]
    held = {p.strategy_id: p.qty for p in broker.store.get_open_positions()}
    assert victim not in held                                  # flat, off target

    retry = _FakeBroker(store=broker.store)                    # collateral back
    second = _run(retry, bars=bars)
    row = next(s for s in second.sleeves if s["strategy_id"] == victim)
    assert row["skip"].startswith("retry") and row["orders"][0]["status"] == "filled"
    held = {p.strategy_id: p.qty for p in broker.store.get_open_positions()}
    assert held[victim] < 0
    # A sleeve on its target's side is still traded once per session only.
    row = next(s for s in second.sleeves if s["strategy_id"] == drifter)
    assert row["skip"] == "already traded this session" and row["orders"] == []


def test_slow_history_fetch_is_bounded_by_the_step_timeout(paper_env):
    """The SPY top-up runs in a worker thread, so asyncio.wait_for cuts a
    stalled fetch off instead of waiting for it."""
    import threading
    import time as _time

    release = threading.Event()

    def _stall():
        release.wait(10)
        return None

    async def _bounded():
        t0 = _time.monotonic()
        try:
            await asyncio.wait_for(fwd.run_forward_tests(
                bars_by_symbol={"SPY": pd.DataFrame({"Close": _spy(n=100)})},
                macro_dto=_macro(), now=NOW, broker=_FakeBroker(),
                fetch_history=_stall, market_open=lambda _n: True), timeout=0.3)
        except asyncio.TimeoutError:
            return _time.monotonic() - t0
        finally:
            release.set()
        return None

    elapsed = asyncio.run(_bounded())
    assert elapsed is not None and elapsed < 2.0


def test_history_top_up_is_fetched_once_per_session(paper_env):
    calls = []
    long_bars = pd.DataFrame({"Close": _spy(n=1200)})

    def _fetch():
        calls.append(1)
        return long_bars

    short = {"SPY": pd.DataFrame({"Close": _spy(n=100)})}
    session = datetime(2026, 11, 23).date()
    a = fwd._spy_closes(short, session, _fetch)
    b = fwd._spy_closes(short, session, _fetch)
    assert calls == [1] and len(a) == len(b) == 1200
    fwd._spy_closes(short, datetime(2026, 11, 24).date(), _fetch)
    assert calls == [1, 1]

    def _broken():
        calls.append("x")
        raise RuntimeError("down")

    fwd._spy_closes(short, session, _broken)
    fwd._spy_closes(short, session, _broken)
    assert calls.count("x") == 2                               # a failure is not cached


def _yesterday_fill(store, **kw) -> None:
    """A seed fill stamped in the previous session (not "traded today")."""
    import data.paper_account_store as pas
    from datetime import timedelta

    saved = pas.datetime

    class _Prev(datetime):
        @classmethod
        def now(cls, tz=None):
            t = NOW - timedelta(days=3)
            return t if tz is not None else t.replace(tzinfo=None)

    pas.datetime = _Prev
    try:
        assert store.apply_fill(**kw)
    finally:
        pas.datetime = saved


def _seed_short(store, sid: str, qty: float, price: float) -> None:
    _yesterday_fill(store, client_order_id=f"seed-short-{sid}", symbol="SPY", side="sell",
                    qty=qty, fill_price=price, strategy_id=sid,
                    allow_short=True, collateral_required=qty * price)


def test_short_to_long_flip_open_is_judged_as_new_risk(paper_env, monkeypatch):
    """Kill switch on: the cover of a short goes through, but the long it flips
    into is new risk and is blocked (the stale pre-order snapshot must not make
    it look like a second cover). The regime vetoes are switched back on for
    sleeves here: this test uses the macro kill switch as its blocker."""
    from types import SimpleNamespace

    monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", False, raising=False)
    px = float(_spy(end="2026-11-20").iloc[-1])
    exp = _expected_orders()
    sid = next(s for s, e in exp.items() if e > 0)
    broker = _FakeBroker(price=px)
    # Short 50 shares; the long target is ~2000/px (~21) shares, < 50.
    _seed_short(broker.store, sid, qty=50.0, price=px)
    macro = SimpleNamespace(killSwitch=True, data_unavailable=True, market_regime="RISK OFF",
                            hmm_risk_on_probability=None, vix=20.0)
    report = _run(broker, macro_dto=macro) if False else asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": _spy(end="2026-11-20")})},
        macro_dto=macro, now=NOW, broker=broker, fetch_history=None,
        market_open=lambda _n: True))
    row = next(s for s in report.sleeves if s["strategy_id"] == sid)
    statuses = [o["status"] for o in row["orders"]]
    assert statuses[0] == "filled" and len(statuses) == 2 and statuses[1] != "filled", row
    held = {p.strategy_id: p.qty for p in broker.store.get_open_positions()}
    assert sid not in held


def test_rejected_close_never_opens_the_other_side(paper_env):
    """A flip whose close is rejected sends no open."""
    px = float(_spy(end="2026-11-20").iloc[-1])
    exp = _expected_orders()
    sid = next(s for s, e in exp.items() if e > 0)
    broker = _FakeBroker(price=px)
    _seed_short(broker.store, sid, qty=1.0, price=px)

    async def _reject(intent):
        from execution.broker_base import OrderResult, OrderStatus

        broker.submitted.append(intent)
        return OrderResult(intent.client_order_id, None, OrderStatus.REJECTED)

    broker.submit_order = _reject
    report = _run(broker)
    row = next(s for s in report.sleeves if s["strategy_id"] == sid)
    assert [o["status"] for o in row["orders"]] == ["rejected"]


def test_sleeve_long_cannot_spend_short_collateral(paper_env):
    """Cash barely above one sleeve's short buy-back reserve: the other
    sleeves' new longs are withheld, the short sleeve (at target) is kept."""
    from execution.broker_base import AccountSnapshot

    spy = _spy(end="2026-11-20").iloc[:-2]          # MACD_LongShort is short here
    px = float(spy.iloc[-1])
    exp = {t.strategy_id: t.exposure for t in fwd.target_exposures(spy)}
    shorter = next(s for s, e in exp.items() if e < 0)
    longs = [s for s, e in exp.items() if e > 0]
    broker = _FakeBroker(price=px)
    qty = math.trunc(2000.0 / px * 1e6) / 1e6       # its exact target
    _seed_short(broker.store, shorter, qty=qty, price=px)
    reserve = qty * px * (1 + fwd.SHORT_COLLATERAL_CUSHION)
    real = broker.get_account

    async def _tight_cash():
        acct = await real()
        return AccountSnapshot(equity=acct.equity, cash=reserve + 50.0, buying_power=reserve)

    broker.get_account = _tight_cash
    report = asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": spy})}, macro_dto=_macro(), now=NOW,
        broker=broker, fetch_history=None, market_open=lambda _n: True))
    assert report.ran, report.reason
    for sid in longs:
        row = next(s for s in report.sleeves if s["strategy_id"] == sid)
        assert [o["status"] for o in row["orders"]] == ["skipped"], row
    held = {p.strategy_id: p.qty for p in broker.store.get_open_positions()}
    assert set(held) == {shorter} and held[shorter] < 0


def test_cached_top_up_older_than_the_cycle_bars_is_refetched(paper_env):
    calls = []
    stale = pd.DataFrame({"Close": _spy(n=1200, end="2026-11-19")})
    fresh = pd.DataFrame({"Close": _spy(n=1200, end="2026-11-20")})
    feeds = [stale, fresh]

    def _fetch():
        calls.append(1)
        return feeds[min(len(calls) - 1, 1)]

    session = datetime(2026, 11, 23).date()
    cycle = {"SPY": pd.DataFrame({"Close": _spy(n=100, end="2026-11-20")})}
    a = fwd._spy_closes(cycle, session, _fetch)        # stale: used, not cached
    b = fwd._spy_closes(cycle, session, _fetch)        # refetched: fresh, cached
    c = fwd._spy_closes(cycle, session, _fetch)        # cache hit
    assert calls == [1, 1]
    assert a.index[-1] < b.index[-1] == c.index[-1]


def test_same_qty_flip_open_is_not_deduped_against_its_close(paper_env):
    """|held| == target: the open leg must still reach the broker (it used to
    share the close's client_order_id and be skipped as a duplicate)."""
    px = float(_spy(end="2026-11-20").iloc[-1])
    exp = _expected_orders()
    sid = next(s for s, e in exp.items() if e > 0)
    broker = _FakeBroker(price=px)
    _seed_short(broker.store, sid, qty=1.0, price=px)
    st = fwd.SleeveState(held_qty=-1.0, avg_entry_price=px, market_value=-px)
    target_qty = math.trunc(exp[sid] * fwd.plan_sleeve(
        fwd.SleeveTarget(sid, "", "", exp[sid], None), st, price=px,
        sleeve_cash=2000.0, band=0.1).sleeve_equity / px * 1e6) / 1e6
    # Re-seed so the short equals the target exactly.
    broker = _FakeBroker(price=px)
    _seed_short(broker.store, sid, qty=target_qty, price=px)
    report = _run(broker)
    row = next(s for s in report.sleeves if s["strategy_id"] == sid)
    mine = [i for i in broker.submitted if i.strategy_id == sid]
    assert [o["status"] for o in row["orders"]] == ["filled", "filled"], row
    assert len(mine) == 2 and mine[0].client_order_id != mine[1].client_order_id
    held = {p.strategy_id: p.qty for p in broker.store.get_open_positions()}
    assert held[sid] > 0


def test_short_reserve_fails_closed():
    from execution.broker_base import PositionSnapshot

    def _p(qty, mv, est=False, sid="macd-trend/MACD_LongShort"):
        return PositionSnapshot(symbol="SPY", qty=qty, avg_entry_price=500.0, market_value=mv,
                                unrealized_pl=0.0, strategy_id=sid, mark_is_estimated=est)

    assert fwd.sleeve_short_reserve([_p(1.0, 500.0)]) == (False, 0.0)
    assert fwd.sleeve_short_reserve([_p(-1.0, -500.0, sid="main_pipeline")]) == (False, 0.0)
    assert fwd.sleeve_short_reserve([_p(-1.0, -500.0)]) == (True, pytest.approx(525.0))
    assert fwd.sleeve_short_reserve([_p(-1.0, -500.0, est=True)]) == (True, math.inf)
    assert fwd.sleeve_short_reserve([_p(float("nan"), -500.0)]) == (True, math.inf)


def test_opposite_side_after_trading_today_is_not_flipped_again(paper_env):
    """A sleeve that traded today and now holds the opposite side of its
    target (its target's sign changed within the session) waits for the next
    session: no second full flip."""
    px = float(_spy(end="2026-11-20").iloc[-1])
    exp = _expected_orders()
    sid = next(s for s, e in exp.items() if e > 0)
    broker = _FakeBroker(price=px)
    assert broker.store.apply_fill(client_order_id="today-short", symbol="SPY", side="sell",
                                   qty=5.0, fill_price=px, strategy_id=sid,
                                   allow_short=True, collateral_required=5.0 * px)
    report = _run(broker)
    row = next(s for s in report.sleeves if s["strategy_id"] == sid)
    assert row["skip"] == "already traded this session" and row["orders"] == []


def test_full_cover_releases_its_whole_reserve(paper_env):
    """Cover marked above its fill value: the reserve is released by quantity,
    so a full cover leaves no phantom reserve blocking another sleeve's long."""
    from execution.broker_base import AccountSnapshot

    spy = _spy(end="2026-11-20")
    px = float(spy.iloc[-1])
    exp = {t.strategy_id: t.exposure for t in fwd.target_exposures(spy)}
    coverer = next(s for s, e in exp.items() if e == 0)       # flat target: full cover
    longs = [s for s, e in exp.items() if e > 0]
    broker = _FakeBroker(price=px)
    qty = 40.0
    _seed_short(broker.store, coverer, qty=qty, price=px)
    real_positions = broker.get_open_positions

    async def _marked_high():
        # Marked 20% above the fill price: reserve = 1.2 x fill value x 1.05.
        import dataclasses
        return [dataclasses.replace(p, market_value=p.qty * px * 1.2)
                for p in await real_positions()]

    broker.get_open_positions = _marked_high
    real_account = broker.get_account
    reserve = qty * px * 1.2 * (1 + fwd.SHORT_COLLATERAL_CUSHION)
    need_all = sum(math.trunc(exp[s] * 2000.0 / px * 1e6) / 1e6 for s in longs) * px * (
        1 + fwd.SHORT_COLLATERAL_CUSHION)

    async def _cash():
        acct = await real_account()
        # Enough for the cover (fill value) plus every long, not for a phantom reserve.
        return AccountSnapshot(equity=acct.equity, cash=qty * px + need_all + 10.0,
                               buying_power=0.0)

    broker.get_account = _cash
    assert reserve > qty * px  # the phantom would be > 0 under a value-based release
    report = _run(broker)
    assert report.ran, report.reason
    row = next(s for s in report.sleeves if s["strategy_id"] == coverer)
    assert [o["status"] for o in row["orders"]] == ["filled"], row
    for sid in longs:
        r = next(s for s in report.sleeves if s["strategy_id"] == sid)
        assert r["orders"] and r["orders"][-1]["status"] == "filled", r


def test_start_of_day_write_rechecks_persist(paper_env, monkeypatch):
    import execution.start_of_day_equity as sod

    writes = []
    monkeypatch.setattr(sod, "record_if_new_session", lambda eq, now, **kw: writes.append(eq) or eq)
    monkeypatch.setattr(sod, "get_record", lambda *a, **k: None)
    broker = _FakeBroker()
    _run(broker, may_persist=lambda: False)
    assert writes == []
    _run(_FakeBroker(), may_persist=lambda: True)
    assert len(writes) == 1


def test_risk_gate_market_hours_still_blocks_sleeve_orders(paper_env, monkeypatch):
    """The fixture pins NOW inside regular hours; it does not turn the gate's
    hours check off. At a fixed after-hours instant (17:00 ET), with the
    runner's own market-open gate forced open, the real PreTradeRiskGate
    rejects every sleeve order and nothing fills."""
    monkeypatch.setattr(settings, "RISK_GATE_ENFORCE_MARKET_HOURS", True, raising=False)
    after_hours = datetime(2026, 11, 23, 22, 0, tzinfo=timezone.utc)
    broker = _FakeBroker()
    report = asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": _spy(end="2026-11-20")})},
        macro_dto=_macro(), now=after_hours, broker=broker, fetch_history=None,
        market_open=lambda _n: True))
    assert report.ran, report.reason
    orders = [o for s in report.sleeves for o in s["orders"]]
    assert orders and all(o["status"] in ("rejected", "error") for o in orders)
    assert all("market_hours" in (o["error"] or "") for o in orders)
    assert broker.submitted == [] and broker.store.get_open_positions() == []


# ---------------------------------------------------------------------------
# forward-test-sleeve-regime-exemption (2026-11-23): sleeves skip the risk
# gate's regime vetoes (FORWARD_TEST_SKIP_REGIME_GATES, default on); every
# other check still applies.
# ---------------------------------------------------------------------------

def _risk_off_macro():
    from types import SimpleNamespace

    # Both regime vetoes would fire: HMM risk-off 1.0 and the macro kill switch.
    return SimpleNamespace(killSwitch=True, data_unavailable=False, market_regime="RISK OFF",
                           hmm_risk_on_probability=0.0, vix=20.0)


def _run_with(broker, macro):
    return asyncio.run(fwd.run_forward_tests(
        bars_by_symbol={"SPY": pd.DataFrame({"Close": _spy(end="2026-11-20")})},
        macro_dto=macro, now=NOW, broker=broker, fetch_history=None,
        market_open=lambda _n: True))


def test_regime_vetoes_do_not_block_sleeve_orders(paper_env, monkeypatch):
    monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", True, raising=False)
    exp = _expected_orders()
    assert any(e > 0 for e in exp.values())
    broker = _FakeBroker()
    report = _run_with(broker, _risk_off_macro())
    assert report.ran, report.reason
    assert report.skipped_risk_checks == ["hmm_regime", "macro_kill_switch"]
    for sid, e in exp.items():
        row = next(s for s in report.sleeves if s["strategy_id"] == sid)
        if e != 0:
            # Longs and the short-opening SELL both fill despite the veto.
            assert [o["status"] for o in row["orders"]] == ["filled"], row
    held = {p.strategy_id: p.qty for p in broker.store.get_open_positions()}
    assert {sid for sid, e in exp.items() if e != 0} == set(held)


@pytest.mark.parametrize("skip,blocked_by", [
    (fwd.SLEEVE_SKIPPED_RISK_CHECKS, None),
    (frozenset(), "macro_kill_switch"),
])
def test_short_opening_sell_skips_the_regime_vetoes(monkeypatch, skip, blocked_by):
    """A sleeve's short-opening SELL is risk-increasing, so the regime vetoes
    would judge it; with the sleeve skip list they do not run at all."""
    from execution.broker_base import AccountSnapshot, OrderIntent, OrderSide
    from execution.risk_gate import PreTradeRiskGate, RiskContext

    monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
    monkeypatch.setattr("execution.kill_switch.GlobalKillSwitch.is_active",
                        lambda self, *a, **k: False, raising=False)
    intent = OrderIntent(strategy_id="macd-trend/MACD_LongShort", symbol="SPY",
                         side=OrderSide.SELL, qty=1.0, allow_short=True)
    ctx = RiskContext(macro=_risk_off_macro(),
                      account=AccountSnapshot(equity=100_000.0, cash=100_000.0,
                                              buying_power=100_000.0),
                      start_of_day_equity=100_000.0, current_prices={"SPY": 700.0},
                      timestamp=NOW, halt_state="NORMAL")
    ok, results = PreTradeRiskGate().run_all(intent, ctx, skip=skip)
    names = [r.check_name for r in results]
    if blocked_by is None:
        assert ok, results
        assert not ({"hmm_regime", "macro_kill_switch"} & set(names))
    else:
        assert not ok and results[-1].check_name == blocked_by


@pytest.mark.parametrize("macro_kw,check", [
    ({"killSwitch": False}, "hmm_regime"),
    ({"hmm_risk_on_probability": None}, "macro_kill_switch"),
])
def test_setting_off_restores_the_regime_vetoes(paper_env, monkeypatch, macro_kw, check):
    monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
    # The hmm_regime veto exists only in HMM_REGIME_GATE_MODE=block (size_down passes it).
    monkeypatch.setattr(settings, "HMM_REGIME_GATE_MODE", "block", raising=False)
    monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", False, raising=False)
    macro = _risk_off_macro()
    for k, v in macro_kw.items():
        setattr(macro, k, v)
    broker = _FakeBroker()
    report = _run_with(broker, macro)
    assert report.ran and report.skipped_risk_checks == []
    orders = [o for s in report.sleeves for o in s["orders"]]
    assert orders and all(o["status"] != "filled" for o in orders)
    assert all(check in (o.get("error") or "") for o in orders), orders
    assert broker.store.get_open_positions() == []


def test_daily_loss_limit_still_blocks_sleeves(paper_env, monkeypatch):
    import execution.start_of_day_equity as sod

    monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", True, raising=False)
    # Start-of-day equity far above the ledger's: a >2% intraday loss.
    monkeypatch.setattr(sod, "record_if_new_session", lambda *a, **k: 10_000_000.0)
    monkeypatch.setattr(sod, "get_record",
                        lambda *a, **k: {"equity": 10_000_000.0, "unpriced_symbols": ()})
    broker = _FakeBroker()
    report = _run_with(broker, _risk_off_macro())
    orders = [o for s in report.sleeves for o in s["orders"]]
    assert orders and all("daily_loss_limit" in (o.get("error") or "") for o in orders), orders
    assert broker.store.get_open_positions() == []


def test_global_kill_switch_still_blocks_sleeves(paper_env, monkeypatch):
    monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", True, raising=False)
    monkeypatch.setattr("execution.kill_switch.GlobalKillSwitch.is_active",
                        lambda self, *a, **k: True, raising=False)
    broker = _FakeBroker()
    report = _run_with(broker, _risk_off_macro())
    orders = [o for s in report.sleeves for o in s["orders"]]
    # Orders were planned (not a vacuous pass) and every one hit the halt.
    assert orders and all(o["status"] == "kill_switch" for o in orders), orders
    assert broker.submitted == []
    assert broker.store.get_open_positions() == []


# Files allowed to build an OrderManager with ``risk_skip``. Each skips only the
# regime vetoes (forward_test_sleeves.SLEEVE_SKIPPED_RISK_CHECKS) on the paper
# ledger: the sleeves themselves (forward-test, per-module and rule-arm), and main_pipeline's paper path behind
# PAPER_PIPELINE_SKIP_REGIME_GATES (main_orchestrator._paper_regime_skip, whose
# skip set is pinned in tests/test_paper_pipeline_regime_skip.py).
_RISK_SKIP_ALLOWED_FILES = frozenset({
    "execution/forward_test_sleeves.py",
    # Paper-lab sleeves skip the same two regime vetoes (sleeve_risk_skip_keeping_missing_macro;
    # the macro check stays when the macro data is missing): the
    # lab's backtests are not regime-gated, so the paper arm trades the same
    # rule as its read. Lab ledger only; never main_pipeline or real money.
    "execution/lab_sleeves.py",
    # Study A1's two arms: the same skip as the lab sleeves, identical for both arms
    # (docs/experiments/a1_agent_picks.md). Agent ledger only; never real money.
    "execution/agent_paper.py",
    "execution/module_sleeves.py",
    "execution/rule_arm_sleeves.py",
    # The paper-sleeves routing (PR 2): builds the per-ledger OrderManager for
    # the three sleeve runners above, with the risk_skip each runner passes.
    "execution/sleeve_ledgers.py",
    "main_orchestrator.py",
})


@pytest.mark.repo_guard
def test_only_forward_test_sleeves_pass_risk_skip():
    """No OrderManager outside the allowlisted paper paths passes risk_skip."""
    import ast

    root = Path(__file__).resolve().parent.parent
    offenders, seen = [], 0
    for path in iter_repo_files("*.py", root):
        rel = path.relative_to(root).as_posix()
        if rel.startswith(("legacy/", "tests/", ".venv/", "webapp/", ".claude/")) \
                or rel in _RISK_SKIP_ALLOWED_FILES:
            continue
        text = path.read_text(encoding="utf-8", errors="ignore")
        if "OrderManager(" not in text:
            continue
        for n in ast.walk(ast.parse(text)):
            if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", None)) == "OrderManager":
                seen += 1
                if any(k.arg == "risk_skip" or k.arg is None for k in n.keywords):
                    offenders.append(f"{rel}:{n.lineno}")
    assert seen, "expected production OrderManager call sites"
    assert offenders == [], offenders


def test_abandoned_cycle_places_no_more_orders(paper_env):
    """``may_persist`` is re-checked before every order, not only before the
    start-of-day write: once the cycle is abandoned (step timeout) a worker
    still in the order loop places nothing more (CLAUDE.md abandon gate)."""
    calls = {"n": 0}

    def may_persist() -> bool:
        calls["n"] += 1
        return calls["n"] == 1  # live for the SOD write, abandoned after

    broker = _FakeBroker()
    report = _run(broker, may_persist=may_persist)
    assert calls["n"] >= 2, "the order loop never consulted may_persist"
    assert broker.submitted == []
    skipped = [o for s in report.sleeves for o in s.get("orders", [])]
    assert skipped and all(o["status"] == "skipped" for o in skipped)


def test_cycle_abandoned_during_the_pre_submit_session_read_places_nothing(paper_env, monkeypatch):
    """Opus API audit f0643 (2026-11-30): ``may_persist`` is re-checked right
    before submission, after the awaited session re-read (and, in pre/post,
    the fresh exit-bid read). Before, it ran only at the top of the order
    loop, so a cycle abandoned during those reads still traded."""
    import execution.extended_quotes as eq

    state = {"live": True, "reads": 0}
    real = eq.paper_session_or_regular

    def _abandon_then_read(*a, **k):
        state["reads"] += 1
        if state["reads"] >= 2:  # the first read is the run's own, before the loop
            state["live"] = False
        return real(*a, **k)

    monkeypatch.setattr(eq, "paper_session_or_regular", _abandon_then_read)
    broker = _FakeBroker()
    report = _run(broker, may_persist=lambda: state["live"])
    assert broker.submitted == []
    orders = [o for s in report.sleeves for o in s.get("orders", [])]
    assert orders and all(o["status"] == "skipped" for o in orders)
    assert all(o["error"] == "cycle abandoned" for o in orders)


# ---------------------------------------------------------------------------
# sw111: the macro carve-out helper the module and lab sleeves use
# ---------------------------------------------------------------------------

class TestSleeveRiskSkipKeepingMissingMacro:
    def _dto(self, unavailable):
        from types import SimpleNamespace

        return SimpleNamespace(data_unavailable=unavailable)

    def test_measured_macro_skips_both_regime_vetoes(self, monkeypatch):
        monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", True, raising=False)
        assert fwd.sleeve_risk_skip_keeping_missing_macro(self._dto(False)) == \
            frozenset({"hmm_regime", "macro_kill_switch"})
        assert fwd.sleeve_risk_skip_keeping_missing_macro(None) == \
            frozenset({"hmm_regime", "macro_kill_switch"})

    def test_unavailable_macro_keeps_the_macro_check(self, monkeypatch):
        monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", True, raising=False)
        assert fwd.sleeve_risk_skip_keeping_missing_macro(self._dto(True)) == \
            frozenset({"hmm_regime"})

    def test_unreadable_macro_counts_as_unavailable(self, monkeypatch):
        monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", True, raising=False)

        class Boom:
            @property
            def data_unavailable(self):
                raise RuntimeError("bad dto")

        assert fwd.sleeve_risk_skip_keeping_missing_macro(Boom()) == frozenset({"hmm_regime"})

    def test_flag_off_skips_nothing(self, monkeypatch):
        monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", False, raising=False)
        assert fwd.sleeve_risk_skip_keeping_missing_macro(self._dto(True)) == frozenset()
        assert fwd.sleeve_risk_skip_keeping_missing_macro(self._dto(False)) == frozenset()

    def test_plain_sleeve_risk_skip_is_unchanged(self, monkeypatch):
        """The plain helper still names both regime vetoes; the forward-test
        sleeves no longer use it directly (see the next test)."""
        monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", True, raising=False)
        assert fwd.sleeve_risk_skip() == frozenset({"hmm_regime", "macro_kill_switch"})


def test_forward_test_sleeves_refuse_buys_while_macro_data_is_unavailable(paper_env, monkeypatch):
    """Missing macro DATA is a fail-closed case, not a regime veto (CONSTRAINT
    #6): the SPY forward-test sleeves keep ``macro_kill_switch`` on then, and
    no BUY fills. (Before this change they skipped it and traded anyway.)"""
    from types import SimpleNamespace

    monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True, raising=False)
    monkeypatch.setattr(settings, "FORWARD_TEST_SKIP_REGIME_GATES", True, raising=False)
    exp = _expected_orders()
    buyers = [sid for sid, e in exp.items() if e > 0]
    assert buyers
    broker = _FakeBroker()
    macro = SimpleNamespace(killSwitch=True, data_unavailable=True, market_regime="RISK OFF",
                            hmm_risk_on_probability=None, vix=20.0)
    report = _run_with(broker, macro)
    assert report.ran, report.reason
    assert report.skipped_risk_checks == ["hmm_regime"]
    for sid in buyers:
        row = next(s for s in report.sleeves if s["strategy_id"] == sid)
        assert all(o["status"] != "filled" for o in row["orders"] if o["side"] == "buy"), row
    assert not [p for p in broker.store.get_open_positions() if p.qty > 0]
