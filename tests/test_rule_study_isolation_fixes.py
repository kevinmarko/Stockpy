"""Review fixes for the rule-study shadow ledger (PR #1336 follow-up).

1. Observe-only symbols never touch the tradeable inner pipeline: a
   perturbation test (add an observe-only name, the tradeable rows stay
   bit-identical) plus their own compute-only pass (rows with Price, ATR and
   Action Signal; forecasts not persisted).
2. The universe cap counts only legs no other source already added.
5. BrokerExecutionStep hands its one market-clock reading to
   ``_execute_broker_orders``.
6. A RuleShadowStep timeout stops its worker thread's writes.
7. Universe retention covers only legs of active studies.
"""
from __future__ import annotations

import asyncio
import threading
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

import main_orchestrator
from data.rule_shadow_store import RuleShadowStore
from pipeline import advisory_inputs as ai
from pipeline import production_steps as ps
from pipeline.context import RunContext
from settings import settings

T0 = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


def _ctx(**kw) -> RunContext:
    noop = lambda *a, **k: None  # noqa: E731
    base = dict(
        force_account=False, started_at=datetime(2026, 11, 24, 15, tzinfo=timezone.utc),
        watchlist_file="watchlist.txt", fetch_account_snapshot_fn=noop,
        build_macro_dto_fn=noop, get_provider_fn=noop, fetch_bars_fn=noop,
        build_context_extras_fn=noop, advisory_evaluate_fn=noop,
    )
    base.update(kw)
    return RunContext(**base)


# ── Finding 1: observe-only symbols stay out of the tradeable pipeline ───────

def _bars(seed: int, n: int = 260) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    idx = pd.bdate_range("2025-11-03", periods=n)
    close = 100.0 * np.exp(np.cumsum(rng.normal(0.0004, 0.015, n)))
    return pd.DataFrame({
        "Open": close * (1 + rng.normal(0, 0.002, n)),
        "High": close * 1.01,
        "Low": close * 0.99,
        "Close": close,
        "Volume": rng.integers(1_000_000, 5_000_000, n).astype(float),
    }, index=idx)


TRADEABLE = ["AAPL", "MSFT", "NVDA"]
OBSERVE = "GONE"


@pytest.fixture
def pipeline_spies(monkeypatch):
    """Deterministic, fast forecasts (recording ``persist`` per symbol) and a
    spy on ``run_pipeline``'s inputs; everything else is the real pipeline."""
    from forecasting_engine import ForecastingEngine

    forecast_calls: list = []
    pipeline_calls: list = []

    def fake_forecast(self, row, current_price, history_series=None, history_df=None,
                      precomputed_garch_annual_vol=None, precomputed_garch_term_structure=None,
                      *, persist=True, cycle_bars=None):
        forecast_calls.append((row.get("Symbol"), persist))
        out = {"Target_Days": 30}
        for h, k in ((10, 1.01), (30, 1.03), (60, 1.05), (90, 1.07)):
            out[f"Forecast_{h}"] = float(current_price) * k
            out[f"Forecast_{h}_Is_Fallback"] = False
        return out

    monkeypatch.setattr(ForecastingEngine, "generate_forecast", fake_forecast)
    real_run_pipeline = main_orchestrator.run_pipeline

    def spy_run_pipeline(*args, **kwargs):
        pipeline_calls.append(kwargs)
        return real_run_pipeline(*args, **kwargs)

    monkeypatch.setattr(main_orchestrator, "run_pipeline", spy_run_pipeline)
    monkeypatch.setattr(settings, "HISTORICAL_STORE_ENABLED", False)
    monkeypatch.setattr(settings, "FORECAST_MAX_CONCURRENCY", 1)
    return forecast_calls, pipeline_calls


def _cycle(with_observe: bool) -> RunContext:
    from data_engine import MockDataEngine

    mock_de = MockDataEngine()
    symbols = TRADEABLE + ([OBSERVE] if with_observe else [])
    tech_raw = {s: _bars(i + 1) for i, s in enumerate(TRADEABLE)}
    tech_raw["SPY"] = _bars(99)
    if with_observe:
        # A near copy of AAPL: any cross-sectional statistic computed over the
        # whole frame (e.g. the CoVaR proxy's max pairwise correlation) moves
        # for every tradeable row if this name leaks into it.
        noise = np.random.default_rng(7).normal(0, 1e-4, len(tech_raw["AAPL"]))
        tech_raw[OBSERVE] = tech_raw["AAPL"].mul(1 + noise, axis=0)
    ctx = _ctx(symbols=symbols)
    ctx.tech_raw = tech_raw
    ctx.fund_raw = mock_de.fetch_fundamentals_raw(symbols)
    ctx.macro_raw = mock_de.fetch_macro_raw()
    if with_observe:
        ctx.context_extras[ps._RULE_STUDY_OBSERVE_ONLY_KEY] = [OBSERVE]
    ps.RunPipelineStep().run(ctx)
    return ctx


_TRADEABLE_COLS = ["Symbol", "Score", "Action Signal", "Kelly Target", "Advice"]


def test_observe_only_symbol_does_not_perturb_tradeable_rows(pipeline_spies):
    forecast_calls, pipeline_calls = pipeline_spies
    base = _cycle(with_observe=False)
    pert = _cycle(with_observe=True)

    # The tradeable run never received the observe-only symbol at all.
    tradeable_call = pipeline_calls[-1]
    assert OBSERVE not in tradeable_call["tickers"]
    assert OBSERVE not in tradeable_call["tech_raw"] and "SPY" in tradeable_call["tech_raw"]
    assert OBSERVE not in tradeable_call["fund_raw"]

    def _key(df):
        cols = [c for c in _TRADEABLE_COLS if c in df.columns]
        return df[cols].sort_values("Symbol").reset_index(drop=True)

    assert sorted(pert.dashboard_df["Symbol"]) == sorted(TRADEABLE)
    pd.testing.assert_frame_equal(_key(base.dashboard_df), _key(pert.dashboard_df))
    # The whole tradeable frame, not only the decision columns.
    pd.testing.assert_frame_equal(
        base.dashboard_df.sort_values("Symbol").reset_index(drop=True),
        pert.dashboard_df.sort_values("Symbol").reset_index(drop=True),
    )

    # The cycle's pre-computed cross-sectional state (what every tradeable
    # name is ranked against, and what AdvisoryOverlayStep reuses) is built
    # over exactly the same names: before the fix the observe-only symbol had
    # its own multifactor entry and an extra LightGBM score in it.
    sb = ps._scoring_context_extras(base.context_extras["shared_context"])
    sp = ps._scoring_context_extras(pert.context_extras["shared_context"])
    assert sorted(sb) == sorted(sp)
    for name, value in sb.items():
        if isinstance(value, dict):
            assert sorted(map(str, value)) == sorted(map(str, sp[name])), name
            assert OBSERVE not in {str(k).upper() for k in sp[name]}, name

    # The observe-only name still gets its exit row, scored but not persisted.
    rows = pert.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY]
    assert list(rows["Symbol"]) == [OBSERVE]
    for col in ("Price", "ATR", "Action Signal"):
        assert col in rows.columns
    assert np.isfinite(float(rows["Price"].iloc[0])) and float(rows["ATR"].iloc[0]) > 0
    assert isinstance(rows["Action Signal"].iloc[0], str) and rows["Action Signal"].iloc[0] != ""
    assert OBSERVE not in pert.symbols
    observe_forecasts = [p for s, p in forecast_calls if s == OBSERVE]
    assert observe_forecasts == [False]
    assert all(p for s, p in forecast_calls if s != OBSERVE)


def test_observe_pass_skipped_when_the_cycle_may_not_persist(pipeline_spies, monkeypatch):
    from pipeline.synthetic_gate import SYNTHETIC_FLAG_KEY

    ctx = _ctx(symbols=["AAPL", OBSERVE])
    ctx.context_extras[SYNTHETIC_FLAG_KEY] = True
    assert ps._run_rule_study_observe_pass(ctx, {OBSERVE}, None) is None


def test_observe_pass_failure_is_no_row_not_a_raise(monkeypatch):
    def boom(self, ctx):
        raise RuntimeError("bad bars")

    monkeypatch.setattr(ps.TrendVolatilityStep, "run", boom)
    ctx = _ctx(symbols=["AAPL", OBSERVE])
    ctx.tech_raw = {OBSERVE: _bars(3)}
    assert ps._run_rule_study_observe_pass(ctx, {OBSERVE}, None) is None


def test_split_keeps_the_observe_pass_rows():
    ctx = _ctx(symbols=["AAPL", OBSERVE],
               dashboard_df=pd.DataFrame({"Symbol": ["AAPL", OBSERVE], "Price": [1.0, 2.0]}))
    ctx.context_extras[ps._RULE_STUDY_OBSERVE_ONLY_KEY] = [OBSERVE]
    ctx.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY] = pd.DataFrame(
        {"Symbol": [OBSERVE], "Price": [9.0]})
    ps._split_rule_study_observe_rows(ctx)
    rows = ctx.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY]
    assert list(rows["Symbol"]) == [OBSERVE] and float(rows["Price"].iloc[0]) == 9.0
    assert list(ctx.dashboard_df["Symbol"]) == ["AAPL"]


# ── Findings 2 and 7: the universe source ────────────────────────────────────

@pytest.fixture
def universe(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.delenv("WATCHLIST", raising=False)
    monkeypatch.setattr(ai, "discovery", lambda *a, **kw: {"candidates": []})
    monkeypatch.setattr(ai, "load_watchlist", lambda *a, **kw: ["MSFT"])
    monkeypatch.setattr(ai, "recently_closed_universe_symbols", lambda held: set())
    monkeypatch.setattr(ai, "_open_pipeline_paper_symbols", lambda: {"HELD1", "HELD2"})
    monkeypatch.setattr(ai, "_agentic_held_symbols", lambda: set())
    monkeypatch.setattr(settings, "SYMBOL_RATING_AUTO_DROP_ENABLED", False)
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    monkeypatch.setattr(settings, "RULE_STUDY_MAX_UNIVERSE_SYMBOLS", 25)


def _open(symbols, study_id="s2_atr_stop"):
    st = RuleShadowStore()  # conftest-isolated default DB
    legs = []
    for i, sym in enumerate(symbols):
        legs.append({"study_id": study_id, "arm": "A", "symbol": sym,
                     "source_entry_ts": T0 + timedelta(days=i), "source_entry_price": 100.0,
                     "qty": 1.0, "atr_multiple": 2.5, "entry_atr": 2.0,
                     "atr_source": "entry_snapshot"})
    st.open_legs(legs, opened_at=T0)
    return st


def test_cap_applies_after_subtracting_the_existing_universe(universe, monkeypatch):
    # The two newest legs are names main_pipeline still holds; they must not
    # use up the cap the older, observe-only legs need.
    _open(["OLD1", "OLD2", "HELD1", "HELD2"])
    monkeypatch.setattr(settings, "RULE_STUDY_MAX_UNIVERSE_SYMBOLS", 2)
    build = ai.build_universe_detailed(None)
    assert {"OLD1", "OLD2"} <= set(build.symbols)
    assert build.rule_study_observe_only == frozenset({"OLD1", "OLD2"})
    assert build.rule_study_legs == frozenset({"OLD1", "OLD2", "HELD1", "HELD2"})


def test_cap_still_bounds_the_added_symbols(universe, monkeypatch):
    _open(["OLD1", "OLD2", "NEW1"])
    monkeypatch.setattr(settings, "RULE_STUDY_MAX_UNIVERSE_SYMBOLS", 1)
    build = ai.build_universe_detailed(None)
    assert build.rule_study_observe_only == frozenset({"NEW1"})
    assert "OLD1" not in build.symbols and "OLD2" not in build.symbols


def test_legs_of_an_inactive_study_pin_nothing(universe, monkeypatch):
    _open(["LIVE"], study_id="s2_atr_stop")
    _open(["DEAD"], study_id="s9_retired")
    build = ai.build_universe_detailed(None)
    assert "LIVE" in build.rule_study_legs
    assert "DEAD" not in build.symbols and "DEAD" not in build.rule_study_legs


def test_no_active_study_adds_nothing(universe, monkeypatch):
    import execution.rule_studies as rstud

    _open(["LIVE"])
    monkeypatch.setattr(rstud, "active_studies", lambda studies=None: ())
    build = ai.build_universe_detailed(None)
    assert build.rule_study_legs == frozenset() and "LIVE" not in build.symbols


def test_store_open_leg_symbols_filters_by_study():
    st = _open(["AAA"], study_id="s2_atr_stop")
    _open(["BBB"], study_id="s9_retired")
    assert set(st.open_leg_symbols()) == {"AAA", "BBB"}
    assert st.open_leg_symbols(study_ids=["s2_atr_stop"]) == ["AAA"]
    assert st.open_leg_symbols(study_ids=[]) == []


# ── Finding 5: one market-clock reading ──────────────────────────────────────

def test_broker_step_passes_its_clock_reading(monkeypatch):
    import shared.market_hours as mh

    seen: dict = {}

    async def fake_exec(final_df, dry_run, macro_dto=None, may_persist=None, cycle_id=None,
                        market_open=None):
        seen["market_open"] = market_open

    monkeypatch.setattr(main_orchestrator, "_execute_broker_orders", fake_exec)
    monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: True)
    monkeypatch.setattr(settings, "ADVISORY_ONLY", False)
    ctx = _ctx(dashboard_df=pd.DataFrame({"Symbol": ["AAPL"], "Action Signal": ["BUY"]}))
    asyncio.run(ps.BrokerExecutionStep().run(ctx))
    assert seen["market_open"] is True
    assert ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY]["open"] is True


def test_execute_broker_orders_uses_the_passed_reading(monkeypatch):
    from tests.test_execute_broker_orders import (
        MockBroker, _FakeKillSwitch, _install_enabled_broker_stack, _make_ts_store,
    )

    df = pd.DataFrame([{"Symbol": "AAPL", "Action Signal": "STRONG BUY", "Kelly Target": 0.1,
                        "Price": 100.0}])
    # The clock would say "open", but the step's reading said closed: nothing goes.
    broker = MockBroker(equity=100_000.0)
    _install_enabled_broker_stack(monkeypatch, broker=broker, ts_store=_make_ts_store(),
                                  kill_switch=_FakeKillSwitch(active=False), market_open=True)
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False, market_open=False))
    assert broker.submitted == []

    # And the other way round: the clock now says closed, the reading said open.
    broker2 = MockBroker(equity=100_000.0)
    _install_enabled_broker_stack(monkeypatch, broker=broker2, ts_store=_make_ts_store(),
                                  kill_switch=_FakeKillSwitch(active=False), market_open=False)
    asyncio.run(main_orchestrator._execute_broker_orders(df, dry_run=False, market_open=True))
    assert [i.symbol for i in broker2.submitted] == ["AAPL"]


# ── Finding 6: a timed-out RuleShadowStep writes nothing more ────────────────

def test_timeout_stops_the_worker_threads_writes(monkeypatch):
    import execution.rule_shadow as rs

    seen: dict = {}

    def slow_run(**kw):
        seen["before"] = kw["may_persist"]()
        threading.Event().wait(1.0)  # outlives the step's 0.2 s budget
        seen["after"] = kw["may_persist"]()
        return {"opened": 0, "closed": 0}

    monkeypatch.setattr(rs, "run_rule_shadow", slow_run)
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    monkeypatch.setattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 0.2)
    ctx = _ctx(dashboard_df=pd.DataFrame({"Symbol": ["AAPL"], "Action Signal": ["BUY"]}))
    # asyncio.run joins the default executor, so the leftover thread has
    # finished (and re-checked may_persist) by the time it returns.
    asyncio.run(ps.RuleShadowStep().run(ctx))
    assert seen == {"before": True, "after": False}
    assert "rule_shadow" not in ctx.context_extras


# ── Rule study S4 (D2 PR 1): collection stays out of orders, the freeze and Kelly ──

def test_deferral_collection_never_reaches_orders_or_the_paper_account():
    """The deferral code paths (A legs, B resolution) only read the paper
    store and write the shadow store: no order, no fill, no trades row, so
    nothing reaches the freeze count or Kelly."""
    import ast
    import inspect

    import execution.rule_shadow as rsh

    src = inspect.getsource(rsh)
    tree = ast.parse(src)
    imported = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
    for banned in ("execution.order_manager", "transactions_store", "execution.fmp_paper_broker",
                   "execution.broker_base", "data.broker_fills_store"):
        assert banned not in imported, banned
    for fn in (rsh.plan_deferral_entries, rsh._open_deferral_entries, rsh._resolve_deferrals):
        body = inspect.getsource(fn)
        for call in ("apply_fill", "record_trade", "submit", "place_order"):
            assert f".{call}(" not in body, (fn.__name__, call)


def test_ext_spread_is_log_only_in_the_orchestrator():
    """``ext_buy_spread`` is written from the ask and read only into the
    decision row's ``ext_spread_bps`` field: no order decision reads it."""
    import inspect

    src = inspect.getsource(main_orchestrator._execute_broker_orders)
    uses = [ln.strip() for ln in src.splitlines() if "ext_buy_spread" in ln and not ln.strip().startswith("#")]
    reads = [u for u in uses if "ext_buy_spread.get(" in u]
    assert reads and all(u.startswith('fields["ext_spread_bps"]') for u in reads), reads


# ── Rule study S6 (D2 S6 PR 1): collection stays out of orders, the freeze and Kelly ──

def test_sizing_collection_never_reaches_orders_the_paper_account_or_kelly():
    """The sizing code paths only read the paper store and the decision log and
    write the shadow store: no order, no fill, no trades row (so nothing reaches
    the freeze count or Kelly), and no Kelly computation of their own."""
    import ast
    import inspect

    import execution.paper_probe as pp
    import execution.rule_shadow as rsh

    for mod in (rsh, pp):
        imported = set()
        for node in ast.walk(ast.parse(inspect.getsource(mod))):
            if isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module)
            elif isinstance(node, ast.Import):
                imported.update(a.name for a in node.names)
        for banned in ("execution.order_manager", "transactions_store", "execution.fmp_paper_broker",
                       "execution.broker_base", "data.broker_fills_store", "sizing.kelly", "main_orchestrator"):
            assert banned not in imported, (mod.__name__, banned)
    for fn in (rsh.plan_sizing_entries, rsh._open_sizing_entries):
        body = inspect.getsource(fn)
        for call in ("apply_fill", "record_trade", "submit", "place_order", "aggregate_kelly"):
            assert call not in body, (fn.__name__, call)


def test_sizing_path_is_log_only_in_the_orchestrator():
    """The row's ``Sizing_Path`` is read only into the decision row's
    ``sizing_path`` field: no order decision reads it."""
    import inspect

    src = inspect.getsource(main_orchestrator._execute_broker_orders)
    uses = [ln.strip() for ln in src.splitlines() if "Sizing_Path" in ln and not ln.strip().startswith("#")]
    assert uses == ['_sp = (row or {}).get("Sizing_Path")'], uses


# ── Rule study S5 (D2 S5 PR 1): collection stays out of orders, the freeze and Kelly ──

def test_exit_rules_collection_never_reaches_orders_the_paper_account_or_kelly():
    """The exit-rules code paths (the evaluator, the mark raise, the time-stop
    clock) only read the paper store and write the shadow store: no order, no
    fill, no trades row (so nothing reaches the freeze count or Kelly). The
    shared pure evaluators in paper_entry_rules import no order or store code."""
    import ast
    import inspect

    import execution.paper_entry_rules as per
    import execution.rule_shadow as rsh

    imported = set()
    for node in ast.walk(ast.parse(inspect.getsource(per))):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported.update(a.name for a in node.names)
    for banned in ("execution.order_manager", "transactions_store", "execution.fmp_paper_broker",
                   "execution.broker_base", "data.broker_fills_store", "data.paper_account_store",
                   "sizing.kelly", "main_orchestrator"):
        assert banned not in imported, banned
    for fn in (rsh.evaluate_exit_rules_leg, rsh.exit_rules_guard_blocked, rsh._recompute_time_stop_due,
               rsh._high_water_split, rsh.plan_new_legs, per.evaluate_trailing_stop, per.time_stop_due):
        body = inspect.getsource(fn)
        for call in ("apply_fill", "record_trade", "submit", "place_order", "aggregate_kelly"):
            assert f"{call}(" not in body, (fn.__name__, call)
    # PR 1 kept the shadow's close reasons out of the live paper exit code; D2 S5
    # PR 3 brings them in, only behind S5's two paper-only adoption keys
    # (tests/test_execute_broker_orders_s5_exit_rules.py pins keys-off orders):
    # the shadow itself still never imports the orchestrator.
    src = inspect.getsource(main_orchestrator)
    assert "PAPER_PIPELINE_TRAILING_STOP_ENABLED" in src and "PAPER_PIPELINE_TIME_STOP_SESSIONS" in src
    shadow_imports = {n.module for n in ast.walk(ast.parse(inspect.getsource(rsh)))
                      if isinstance(n, ast.ImportFrom) and n.module}
    assert "main_orchestrator" not in shadow_imports
