"""S3 entry-rule arms, lead wiring: the regime-veto verdict and HMM p per BUY
candidate, and the in-memory hand-off of the cycle's candidates from
``main_orchestrator._execute_broker_orders`` through BrokerExecutionStep to
RuleShadowStep (``.claude/s3_entry_rule_arms_implementation_plan.md``)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from types import SimpleNamespace

import pandas as pd

import main_orchestrator
from pipeline import production_steps as ps
from pipeline.context import RunContext
from settings import settings
from tests.test_paper_entry_rules import _flags, _row, _stack


def _ctx(**kw) -> RunContext:
    noop = lambda *a, **k: None  # noqa: E731
    base = dict(
        force_account=False, started_at=datetime(2026, 11, 25, 15, tzinfo=timezone.utc),
        watchlist_file="watchlist.txt", fetch_account_snapshot_fn=noop,
        build_macro_dto_fn=noop, get_provider_fn=noop, fetch_bars_fn=noop,
        build_context_extras_fn=noop, advisory_evaluate_fn=noop,
    )
    base.update(kw)
    return RunContext(**base)


def _macro(p, threshold=0.80):
    return SimpleNamespace(hmm_risk_on_probability=p, hmm_risk_off_block_threshold=threshold)


# ── _regime_veto_verdict ─────────────────────────────────────────────────────

def test_macro_held_buy_is_a_macro_kill_switch_veto():
    row = {"Action Signal": "BUY", "Action_Signal_Advisory": "HOLD"}
    assert main_orchestrator._regime_veto_verdict(row, _macro(0.9)) == "macro_kill_switch"


def test_high_hmm_risk_off_is_an_hmm_veto_and_low_is_none():
    assert main_orchestrator._regime_veto_verdict({}, _macro(0.10)) == "hmm_regime"   # risk-off 0.90 > 0.80
    assert main_orchestrator._regime_veto_verdict({}, _macro(0.25)) is None          # risk-off 0.75
    assert main_orchestrator._regime_veto_verdict({}, _macro(0.20)) is None          # 0.80 is not > 0.80


def test_unmeasured_regime_is_unavailable_never_a_pass():
    assert main_orchestrator._regime_veto_verdict({}, None) == "unavailable"
    assert main_orchestrator._regime_veto_verdict({}, _macro(None)) == "unavailable"
    assert main_orchestrator._regime_veto_verdict({}, _macro(float("nan"))) == "unavailable"
    assert main_orchestrator._regime_veto_verdict({}, _macro(0.5, threshold=float("nan"))) == "unavailable"


def test_hmm_p_helper_rejects_out_of_range_and_non_finite():
    assert main_orchestrator._hmm_risk_on_or_none(_macro(0.4)) == 0.4
    for bad in (None, float("nan"), 1.5, -0.1, "x"):
        assert main_orchestrator._hmm_risk_on_or_none(_macro(bad)) is None
    assert main_orchestrator._hmm_risk_on_or_none(None) is None


# ── _execute_broker_orders publishes the candidates ─────────────────────────

def _log_on(monkeypatch):
    monkeypatch.setattr(main_orchestrator.settings, "ENTRY_DECISION_LOG_ENABLED", True, raising=False)


def test_candidates_are_published_with_regime_fields(monkeypatch):
    _flags(monkeypatch)
    _log_on(monkeypatch)
    broker, _ = _stack(monkeypatch)
    out: dict = {}
    asyncio.run(main_orchestrator._execute_broker_orders(
        pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]), dry_run=False,
        may_persist=lambda: True, cycle_id="cyc-s3", entry_candidates_out=out,
    ))
    assert len(broker.submitted) == 1
    assert out["cycle_id"] == "cyc-s3" and isinstance(out["decided_at"], datetime)
    (cand,) = out["candidates"]
    assert cand["symbol"] == "AAA" and cand["outcome"] == "taken"
    assert cand["decision_price"] == 20.0
    # No macro DTO this cycle: the regime is unmeasured, never "no veto".
    assert cand["rule_regime"] == "unavailable"
    assert cand["hmm_risk_on_probability"] is None


def test_candidates_published_even_when_the_store_write_is_gated_off(monkeypatch):
    # The in-memory hand-off is independent of the DB write; RuleShadowStep
    # applies its own should_persist gate before writing any leg.
    _flags(monkeypatch)
    _log_on(monkeypatch)
    _stack(monkeypatch)
    out: dict = {}
    asyncio.run(main_orchestrator._execute_broker_orders(
        pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]), dry_run=False,
        may_persist=lambda: False, cycle_id="cyc-s3", entry_candidates_out=out,
    ))
    assert [c["symbol"] for c in out["candidates"]] == ["AAA"]


def test_dry_run_publishes_nothing(monkeypatch):
    _flags(monkeypatch)
    _log_on(monkeypatch)
    _stack(monkeypatch)
    out: dict = {}
    asyncio.run(main_orchestrator._execute_broker_orders(
        pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]), dry_run=True,
        may_persist=lambda: True, entry_candidates_out=out,
    ))
    assert out == {}


def test_log_off_publishes_nothing(monkeypatch):
    _flags(monkeypatch)
    monkeypatch.setattr(main_orchestrator.settings, "ENTRY_DECISION_LOG_ENABLED", False, raising=False)
    _stack(monkeypatch)
    out: dict = {}
    asyncio.run(main_orchestrator._execute_broker_orders(
        pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]), dry_run=False,
        may_persist=lambda: True, entry_candidates_out=out,
    ))
    assert out == {}


# ── BrokerExecutionStep -> ctx -> RuleShadowStep ─────────────────────────────

def test_broker_step_puts_candidates_in_ctx(monkeypatch):
    import shared.market_hours as mh

    async def fake_exec(final_df, dry_run, macro_dto=None, may_persist=None, cycle_id=None,
                        market_open=None, entry_candidates_out=None):
        entry_candidates_out.update(cycle_id="c1", decided_at=datetime.now(timezone.utc),
                                    candidates=[{"symbol": "AAA", "outcome": "taken"}])

    monkeypatch.setattr(main_orchestrator, "_execute_broker_orders", fake_exec)
    monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: True)
    monkeypatch.setattr(settings, "ADVISORY_ONLY", False)
    ctx = _ctx(dashboard_df=pd.DataFrame({"Symbol": ["AAA"], "Action Signal": ["BUY"]}))
    asyncio.run(ps.BrokerExecutionStep().run(ctx))
    assert ctx.context_extras[ps._ENTRY_CANDIDATES_KEY]["candidates"][0]["symbol"] == "AAA"


def test_broker_step_sets_no_key_when_no_candidates(monkeypatch):
    import shared.market_hours as mh

    async def fake_exec(final_df, dry_run, macro_dto=None, may_persist=None, cycle_id=None,
                        market_open=None, entry_candidates_out=None):
        return None

    monkeypatch.setattr(main_orchestrator, "_execute_broker_orders", fake_exec)
    monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: True)
    monkeypatch.setattr(settings, "ADVISORY_ONLY", False)
    ctx = _ctx(dashboard_df=pd.DataFrame({"Symbol": ["AAA"], "Action Signal": ["BUY"]}))
    asyncio.run(ps.BrokerExecutionStep().run(ctx))
    assert ps._ENTRY_CANDIDATES_KEY not in ctx.context_extras


def test_broker_step_keeps_a_stand_in_call_shape(monkeypatch):
    """A callee without the parameter is called without it (no TypeError)."""
    import shared.market_hours as mh

    seen: dict = {}

    async def fake_exec(final_df, dry_run, macro_dto=None, may_persist=None):
        seen["called"] = True

    monkeypatch.setattr(main_orchestrator, "_execute_broker_orders", fake_exec)
    monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: True)
    monkeypatch.setattr(settings, "ADVISORY_ONLY", False)
    ctx = _ctx(dashboard_df=pd.DataFrame({"Symbol": ["AAA"], "Action Signal": ["BUY"]}))
    asyncio.run(ps.BrokerExecutionStep().run(ctx))
    assert seen.get("called") is True
