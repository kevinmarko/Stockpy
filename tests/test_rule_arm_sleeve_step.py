"""RuleArmSleeveStep (pipeline/production_steps.py): the wiring of the rule-arm
paper sleeves (Stage 2). The runner itself is tested in
tests/test_rule_arm_sleeves.py; here a stand-in runner checks the step's gates,
what it passes, and that it never raises."""
from __future__ import annotations

import asyncio
import sys
import types
from datetime import datetime, timezone

import pandas as pd
import pytest

from pipeline import production_steps as ps
from pipeline.context import RunContext
from settings import settings

NOW = datetime(2026, 11, 25, 15, tzinfo=timezone.utc)


def _ctx(**kw) -> RunContext:
    noop = lambda *a, **k: None  # noqa: E731
    base = dict(
        force_account=False, started_at=NOW,
        watchlist_file="watchlist.txt", fetch_account_snapshot_fn=noop,
        build_macro_dto_fn=noop, get_provider_fn=noop, fetch_bars_fn=noop,
        build_context_extras_fn=noop, advisory_evaluate_fn=noop,
    )
    base.update(kw)
    return RunContext(**base)


class _Report:
    def __init__(self, payload):
        self.payload = payload

    def to_dict(self):
        return dict(self.payload)


@pytest.fixture
def runner(monkeypatch):
    """A stand-in ``execution.rule_arm_sleeves`` module (installed per test)."""
    seen: dict = {}
    mod = types.ModuleType("execution.rule_arm_sleeves")

    async def run_rule_arm_sleeves(**kw):
        seen.update(kw)
        if seen.get("_raise"):
            raise RuntimeError("runner boom")
        return _Report({"ran": True, "reason": None})

    mod.run_rule_arm_sleeves = run_rule_arm_sleeves
    monkeypatch.setitem(sys.modules, "execution.rule_arm_sleeves", mod)
    monkeypatch.setattr(ps, "should_persist", lambda c: True)
    monkeypatch.setattr(settings, "RULE_ARM_SLEEVES_ENABLED", True)
    return seen


def _with_rows(**kw) -> RunContext:
    ctx = _ctx(dashboard_df=pd.DataFrame({
        "Symbol": ["AAA", "BBB", "BBB"], "Action Signal": ["BUY", "HOLD", "SELL"], "Price": [10.0, 20.0, 20.5],
    }), **kw)
    ctx.context_extras[ps._RULE_STUDY_OBSERVE_ROWS_KEY] = pd.DataFrame(
        {"Symbol": ["OBS"], "Action Signal": ["HOLD"], "Price": [5.0]})
    ctx.context_extras[ps._ENTRY_CANDIDATES_KEY] = {"cycle_id": "c1", "candidates": []}
    ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY] = {"at": NOW, "open": True}
    return ctx


def test_passes_candidates_rows_clock_and_gate(runner):
    ctx = _with_rows()
    asyncio.run(ps.RuleArmSleeveStep().run(ctx))
    assert runner["entry_candidates"] == {"cycle_id": "c1", "candidates": []}
    rows = runner["rows_by_symbol"]
    assert set(rows) == {"AAA", "BBB", "OBS"}
    assert rows["BBB"]["Action Signal"] == "SELL"  # the exit-signal row wins
    assert runner["now"] == NOW and runner["market_open"](NOW) is True
    assert "macro_dto" in runner
    assert runner["may_persist"]() is True
    assert runner["deadline_s"] == pytest.approx(0.8 * float(settings.PIPELINE_STEP_TIMEOUT_SECONDS))
    assert ctx.context_extras["rule_arm_sleeves"] == {"ran": True, "reason": None}


def test_sleeves_off_still_calls_the_runner_for_exits(runner, monkeypatch):
    """The runner runs exits only with the flag off; the step must not skip it,
    or held sleeve positions lose their stop."""
    monkeypatch.setattr(settings, "RULE_ARM_SLEEVES_ENABLED", False)
    ctx = _with_rows()
    asyncio.run(ps.RuleArmSleeveStep().run(ctx))
    assert runner["entry_candidates"] == {"cycle_id": "c1", "candidates": []}


@pytest.mark.parametrize("why", ["synthetic", "force_account"])
def test_gated_cycles_never_call_the_runner(runner, monkeypatch, why):
    kw = {}
    if why == "synthetic":
        monkeypatch.setattr(ps, "should_persist", lambda c: False)
    else:
        kw["force_account"] = True
    ctx = _with_rows(**kw)
    asyncio.run(ps.RuleArmSleeveStep().run(ctx))
    assert runner == {} and "rule_arm_sleeves" not in ctx.context_extras


def test_a_runner_failure_never_raises(runner):
    runner["_raise"] = True
    ctx = _with_rows()
    asyncio.run(ps.RuleArmSleeveStep().run(ctx))  # no exception
    assert "rule_arm_sleeves" not in ctx.context_extras


def test_timeout_stops_further_orders(monkeypatch):
    seen: dict = {}
    mod = types.ModuleType("execution.rule_arm_sleeves")

    async def slow(**kw):
        seen.update(kw)
        await asyncio.sleep(5)

    mod.run_rule_arm_sleeves = slow
    monkeypatch.setitem(sys.modules, "execution.rule_arm_sleeves", mod)
    monkeypatch.setattr(ps, "should_persist", lambda c: True)
    monkeypatch.setattr(settings, "RULE_ARM_SLEEVES_ENABLED", True)
    monkeypatch.setattr(settings, "PIPELINE_STEP_TIMEOUT_SECONDS", 0.05)
    ctx = _with_rows()
    asyncio.run(ps.RuleArmSleeveStep().run(ctx))
    assert seen["may_persist"]() is False  # the stop event is set on timeout
    assert ctx.context_extras["rule_arm_sleeves"] == {"ran": False, "reason": "timed_out"}
