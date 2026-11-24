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


# ── would_be_weight for rule-withheld BUYs ──────────────────────────────────

def test_would_be_weight_prefers_kelly_then_probe_else_none(monkeypatch):
    row = {"Symbol": "AAA", "Regime_Multiplier": 0.5, "Meta_Label_Composite": 1.0, "GARCH_Vol": 0.3}
    assert main_orchestrator._would_be_weight(row, 0.04, 0.02) == 0.04
    # Zero Kelly, probe on: the probe scaled by the regime multiplier.
    assert main_orchestrator._would_be_weight(row, 0.0, 0.02) == 0.02 * 0.5
    # Probe off, or the probe would be withheld: unmeasured, never 0.
    assert main_orchestrator._would_be_weight(row, 0.0, 0.0) is None
    assert main_orchestrator._would_be_weight({**row, "GARCH_Vol": None}, 0.0, 0.02) is None
    assert main_orchestrator._would_be_weight(row, float("nan"), 0.0) is None


def test_runup_skipped_buy_carries_its_would_be_weight(monkeypatch):
    from tests.test_paper_entry_rules import _filters

    _flags(monkeypatch)
    _filters(monkeypatch, runup=0.10)
    _log_on(monkeypatch)
    broker, _ = _stack(monkeypatch)
    row = {**_row("RUN", "BUY", 0.05, 20.0, "Tech"), "ROC_20": 0.30}
    out: dict = {}
    asyncio.run(main_orchestrator._execute_broker_orders(
        pd.DataFrame([row]), dry_run=False, may_persist=lambda: True,
        cycle_id="cyc-s3", entry_candidates_out=out,
    ))
    assert broker.submitted == []
    (cand,) = out["candidates"]
    assert cand["outcome"] == "skipped" and cand["reason"].startswith("runup_20d")
    assert cand["effective_weight"] is None           # nothing was sized live
    assert cand["would_be_weight"] == 0.05            # what it would have been sized at


def test_would_be_weight_round_trips_through_the_store(monkeypatch):
    from data.entry_decision_store import EntryDecisionStore, FRAME_COLUMNS
    from tests.test_paper_entry_rules import _filters

    assert "would_be_weight" in FRAME_COLUMNS
    _flags(monkeypatch)
    _filters(monkeypatch, runup=0.10)
    _log_on(monkeypatch)
    _stack(monkeypatch)
    row = {**_row("RUN", "BUY", 0.05, 20.0, "Tech"), "ROC_20": 0.30}
    asyncio.run(main_orchestrator._execute_broker_orders(
        pd.DataFrame([row]), dry_run=False, may_persist=lambda: True, cycle_id="cyc-s3",
    ))
    rows = EntryDecisionStore().read_frame()
    r = rows[rows["symbol"] == "RUN"].iloc[0]
    assert r["would_be_weight"] == 0.05
    assert pd.isna(r["effective_weight"]) or r["effective_weight"] is None


def test_nan_kelly_never_becomes_a_probe_weight():
    row = {"Symbol": "AAA", "Regime_Multiplier": 0.5, "Meta_Label_Composite": 1.0, "GARCH_Vol": 0.3}
    # Live never sizes a NaN Kelly Target (kelly_unmeasured), probe or not.
    assert main_orchestrator._would_be_weight(row, float("nan"), 0.02) is None


def test_macro_kill_switch_on_the_dto_is_a_veto_for_every_row():
    dto = SimpleNamespace(hmm_risk_on_probability=0.9, hmm_risk_off_block_threshold=0.8, killSwitch=True)
    assert main_orchestrator._regime_veto_verdict({"Action Signal": "BUY"}, dto) == "macro_kill_switch"
    dto_off = SimpleNamespace(hmm_risk_on_probability=0.9, hmm_risk_off_block_threshold=0.8, killSwitch=False)
    assert main_orchestrator._regime_veto_verdict({"Action Signal": "BUY"}, dto_off) is None


# ── S3 pauses while the priority queue reorders candidates ──────────────────

def test_entry_study_pauses_with_the_priority_queue_on():
    from execution import rule_studies as rs

    s3 = rs.get_study("s3_entry_rules")
    live = dict(
        PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5, PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=3,
        PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=2, PAPER_PIPELINE_MAX_RUNUP_20D=0.10,
        HMM_BEAR_MIN_SIZE_MULTIPLIER=0.25, PAPER_PIPELINE_SKIP_REGIME_GATES=True,
        HMM_REGIME_GATE_MODE="size_down",
    )
    assert rs.pause_reason(s3, SimpleNamespace(**live, EXECUTION_PRIORITY_QUEUE_ENABLED=False)) is None
    why = rs.pause_reason(s3, SimpleNamespace(**live, EXECUTION_PRIORITY_QUEUE_ENABLED=True))
    assert why is not None and "EXECUTION_PRIORITY_QUEUE_ENABLED" in why
    # The exit study does not depend on candidate order.
    assert rs.pause_reason(rs.get_study("s2_atr_stop"),
                           SimpleNamespace(**live, EXECUTION_PRIORITY_QUEUE_ENABLED=True)) is None
