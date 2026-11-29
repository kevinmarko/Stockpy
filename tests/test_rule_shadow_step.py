"""RuleShadowStep and the observe-only split
(pipeline/production_steps.py::_split_rule_study_observe_rows)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone

import pandas as pd
import pytest

from pipeline import production_steps as ps
from pipeline.context import RunContext
from pipeline.cycle_abandon import mark_cycle_abandoned
from pipeline.synthetic_gate import SYNTHETIC_FLAG_KEY
from settings import settings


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


def _dash(symbols):
    return pd.DataFrame({"Symbol": symbols, "Close": [100.0 + i for i in range(len(symbols))],
                         "Action Signal": ["BUY"] * len(symbols)})


# ── the split ────────────────────────────────────────────────────────────────

def test_split_moves_observe_only_rows_out_of_every_tradeable_output():
    ctx = _ctx(symbols=["AAPL", "GONE", "MSFT"], dashboard_df=_dash(["AAPL", "gone ", "MSFT"]))
    ctx.dashboard_df.attrs["k"] = "v"
    ctx.context_extras[ps._RULE_STUDY_OBSERVE_ONLY_KEY] = ["GONE"]
    ctx.context_extras[ps._SIGNAL_MODULE_SCORES_KEY] = {
        "scores": {"momentum": {"AAPL": 1.0, "GONE": 2.0}, "value": {"gone": 0.5}}}
    ps._split_rule_study_observe_rows(ctx)
    assert list(ctx.dashboard_df["Symbol"]) == ["AAPL", "MSFT"]
    assert ctx.dashboard_df.attrs.get("k") == "v"
    assert ctx.symbols == ["AAPL", "MSFT"]
    observed = ctx.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY]
    assert list(observed["Symbol"]) == ["gone "]
    scores = ctx.context_extras[ps._SIGNAL_MODULE_SCORES_KEY]["scores"]
    assert scores == {"momentum": {"AAPL": 1.0}, "value": {}}


def test_split_is_a_no_op_without_observe_only_symbols():
    df = _dash(["AAPL"])
    ctx = _ctx(symbols=["AAPL"], dashboard_df=df)
    ps._split_rule_study_observe_rows(ctx)
    assert ctx.dashboard_df is df and ctx.symbols == ["AAPL"]
    assert ps._RULE_STUDY_OBSERVE_ROWS_KEY not in ctx.context_extras


def test_split_without_a_dashboard_still_trims_symbols():
    ctx = _ctx(symbols=["AAPL", "GONE"], dashboard_df=None)
    ctx.context_extras[ps._RULE_STUDY_OBSERVE_ONLY_KEY] = ["GONE"]
    ps._split_rule_study_observe_rows(ctx)
    assert ctx.symbols == ["AAPL"]
    assert ps._RULE_STUDY_OBSERVE_ROWS_KEY not in ctx.context_extras


# ── the step ─────────────────────────────────────────────────────────────────

@pytest.fixture
def captured(monkeypatch):
    calls: list = []

    def fake_run(**kw):
        calls.append(kw)
        return {"opened": 0, "closed": 0}

    import execution.rule_shadow as rs
    monkeypatch.setattr(rs, "run_rule_shadow", fake_run)
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    return calls


def _run(ctx):
    asyncio.run(ps.RuleShadowStep().run(ctx))


def test_step_evaluates_dashboard_plus_observe_rows(captured):
    ctx = _ctx(dashboard_df=_dash(["AAPL"]))
    ctx.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY] = _dash(["GONE"])
    _run(ctx)
    assert len(captured) == 1
    assert sorted(captured[0]["dashboard_df"]["Symbol"]) == ["AAPL", "GONE"]
    assert captured[0]["paper_store"]._readonly is True
    assert captured[0]["may_persist"]() is True
    assert ctx.context_extras["rule_shadow"] == {"opened": 0, "closed": 0}


def test_step_runs_on_observe_rows_alone(captured):
    ctx = _ctx(dashboard_df=pd.DataFrame())
    ctx.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY] = _dash(["GONE"])
    _run(ctx)
    assert list(captured[0]["dashboard_df"]["Symbol"]) == ["GONE"]


@pytest.mark.parametrize("setup", ["disabled", "empty", "synthetic", "abandoned", "dry_run"])
def test_step_gates_write_nothing(captured, monkeypatch, setup):
    ctx = _ctx(dashboard_df=_dash(["AAPL"]))
    if setup == "disabled":
        monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", False)
    elif setup == "empty":
        ctx.dashboard_df = None
    elif setup == "synthetic":
        ctx.context_extras[SYNTHETIC_FLAG_KEY] = True
    elif setup == "abandoned":
        mark_cycle_abandoned(ctx, "test")
    elif setup == "dry_run":
        ctx.force_account = True
    _run(ctx)
    assert captured == []
    assert "rule_shadow" not in ctx.context_extras


def test_step_never_raises(monkeypatch):
    import execution.rule_shadow as rs

    def boom(**kw):
        raise RuntimeError("store down")

    monkeypatch.setattr(rs, "run_rule_shadow", boom)
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    ctx = _ctx(dashboard_df=_dash(["AAPL"]))
    _run(ctx)  # must not raise
    assert "rule_shadow" not in ctx.context_extras


def test_run_pipeline_step_applies_the_split():
    import inspect

    src = inspect.getsource(ps.RunPipelineStep.run)
    assert "_split_rule_study_observe_rows(ctx)" in src
    assert src.index("ctx.dashboard_df = final_df") < src.index("_split_rule_study_observe_rows(ctx)")


# ── Fable pre-PR review follow-ups ───────────────────────────────────────────

def test_gross_cap_ignores_observe_only_rows(monkeypatch):
    monkeypatch.setattr(settings, "MAX_PORTFOLIO_GROSS", 1.0)
    df = pd.DataFrame({"Symbol": ["AAPL", "MSFT", "GONE"], "Kelly Target": [0.5, 0.5, 0.6],
                       "Sizing_Was_Capped": ["No"] * 3, "Sizing_Binding_Constraint": [""] * 3})
    ps._apply_portfolio_gross_cap(df, exclude={"GONE"})
    # AAPL+MSFT = 1.0 is within the cap: GONE's 0.6 must not shrink them.
    assert list(df["Kelly Target"]) == [0.5, 0.5, 0.6]
    df2 = df.copy()
    ps._apply_portfolio_gross_cap(df2)  # without the exclusion it would bind
    assert df2.loc[0, "Kelly Target"] < 0.5


def test_gross_cap_binding_leaves_excluded_rows_untouched(monkeypatch):
    monkeypatch.setattr(settings, "MAX_PORTFOLIO_GROSS", 0.5)
    df = pd.DataFrame({"Symbol": ["AAPL", "MSFT", "GONE"], "Kelly Target": [0.5, 0.5, 0.6],
                       "Sizing_Was_Capped": ["No"] * 3, "Sizing_Binding_Constraint": [""] * 3})
    ps._apply_portfolio_gross_cap(df, exclude={"GONE"})
    assert df.loc[0, "Kelly Target"] == pytest.approx(0.25)
    assert df.loc[2, "Kelly Target"] == 0.6 and df.loc[2, "Sizing_Was_Capped"] == "No"


def test_observe_only_symbols_reach_run_pipelines_inner_context():
    import inspect

    import main_orchestrator

    assert "rule_study_observe_only" in inspect.signature(main_orchestrator.run_pipeline).parameters
    src = inspect.getsource(ps.RunPipelineStep.run)
    assert 'extra_kwargs["rule_study_observe_only"]' in src
    cap_call = inspect.getsource(ps.StrategyEvalStep.run)
    assert "exclude=set(ctx.context_extras.get(_RULE_STUDY_OBSERVE_ONLY_KEY)" in cap_call


def test_step_reuses_the_broker_market_clock(captured, monkeypatch):
    import shared.market_hours as mh

    monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: False)  # "closed" by now
    at = datetime(2026, 11, 24, 20, 59, 50, tzinfo=timezone.utc)
    ctx = _ctx(dashboard_df=_dash(["AAPL"]))
    ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY] = {"at": at, "open": True}
    _run(ctx)
    assert captured[0]["market_open"] is True and captured[0]["now"] == at


def test_step_reads_the_clock_itself_without_a_broker_record(captured, monkeypatch):
    import shared.market_hours as mh

    monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: False)
    _run(_ctx(dashboard_df=_dash(["AAPL"])))
    assert captured[0]["market_open"] is False


def test_step_passes_the_cycle_start_as_aware_utc(monkeypatch):
    """Rule study S4: arm B opens only in a cycle that STARTED after the open
    plus the bars-cache TTL, so the step hands the runner RunContext.started_at
    (naive local time in production) as aware UTC."""
    import execution.rule_shadow as rs

    calls: list = []

    def fake_run(*, dashboard_df, store, paper_store, now, may_persist, market_open,
                 cycle_started_at=None):
        calls.append(cycle_started_at)
        return {}

    monkeypatch.setattr(rs, "run_rule_shadow", fake_run)
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    naive_local = datetime(2026, 12, 1, 10, 0)
    _run(_ctx(dashboard_df=_dash(["AAPL"]), started_at=naive_local))
    assert calls[0] == naive_local.astimezone().astimezone(timezone.utc)
    assert calls[0].tzinfo is timezone.utc
    aware = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)
    _run(_ctx(dashboard_df=_dash(["AAPL"]), started_at=aware))
    assert calls[1] == aware


# ── rule study S5 (D2 S5 PR 1): an abandoned cycle writes no S5 state ─────────

def test_s5_state_writes_stop_when_the_cycle_is_abandoned_mid_run(tmp_path, monkeypatch):
    """The step's ``may_persist`` (should_persist at write time) gates every S5
    write: once the cycle is abandoned, no mark raise, wait or new leg lands."""
    from datetime import timedelta

    import execution.rule_shadow as rsh
    import execution.rule_studies as rs_mod
    from data.rule_shadow_store import RuleShadowStore
    from tests.test_rule_shadow import FakePaperStore
    from tests.test_rule_shadow_s5_exit_rules import S5, SHADOW, _live, row

    monkeypatch.setattr(rs_mod, "SUPPORTED_KINDS", rs_mod.SUPPORTED_KINDS | {rs_mod.KIND_EXIT_RULES})
    store = RuleShadowStore(f"sqlite:///{tmp_path / 's5_step.db'}")
    paper = FakePaperStore(positions=[{"symbol": "AAPL", "qty": 3.0, "avg_entry_price": 100.0}],
                           entry_ts={"AAPL": datetime(2026, 12, 1, 15, 0)},
                           indicators={"AAPL": {"atr_at_entry": 2.0}})
    real = rsh.run_rule_shadow
    first = real(dashboard_df=pd.DataFrame([row()]), store=store, paper_store=paper, now=SHADOW,
                 may_persist=lambda: True, market_open=True, studies=[S5], settings_obj=_live())
    assert first["opened"] == 3
    before = store.read_frame()
    ctx = _ctx(dashboard_df=pd.DataFrame([row(px=108.0)]))

    class _AbandonOnRead:
        def __getattr__(self, name):
            return getattr(store, name)

        def open_legs_frame(self, *a, **k):
            mark_cycle_abandoned(ctx, "step timeout")
            return store.open_legs_frame(*a, **k)

    def wrapped(**kw):
        return real(dashboard_df=kw["dashboard_df"], store=_AbandonOnRead(), paper_store=paper,
                    now=SHADOW + timedelta(hours=1), may_persist=kw["may_persist"], market_open=True,
                    studies=[S5], settings_obj=_live())

    monkeypatch.setattr(rsh, "run_rule_shadow", wrapped)
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    _run(ctx)
    pd.testing.assert_frame_equal(store.read_frame(), before)
    assert set(store.read_frame()["high_water_price"]) == {100.0}
    # The runner did run (and stopped at its first write), not fail early.
    out = ctx.context_extras["rule_shadow"]
    assert out["persist_blocked"] is True and out["error"] is None and out["legs_evaluated"] == 3
