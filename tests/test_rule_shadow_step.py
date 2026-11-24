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
