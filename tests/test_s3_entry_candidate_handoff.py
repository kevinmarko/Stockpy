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


def test_nothing_published_when_the_store_write_is_gated_off(monkeypatch):
    # The arms are fed only with decisions that reached the log, so arm A's
    # agreement check never sees a leg whose live decision row is missing.
    _flags(monkeypatch)
    _log_on(monkeypatch)
    _stack(monkeypatch)
    out: dict = {}
    asyncio.run(main_orchestrator._execute_broker_orders(
        pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]), dry_run=False,
        may_persist=lambda: False, cycle_id="cyc-s3", entry_candidates_out=out,
    ))
    assert out == {}


def test_nothing_published_when_the_store_write_fails(monkeypatch):
    import data.entry_decision_store as eds

    _flags(monkeypatch)
    _log_on(monkeypatch)
    _stack(monkeypatch)

    def boom(self, recorder):
        raise RuntimeError("db locked")

    monkeypatch.setattr(eds.EntryDecisionStore, "write_cycle", boom)
    out: dict = {}
    asyncio.run(main_orchestrator._execute_broker_orders(
        pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]), dry_run=False,
        may_persist=lambda: True, cycle_id="cyc-s3", entry_candidates_out=out,
    ))
    assert out == {}


def test_kill_switch_is_read_once_at_the_start_of_the_cycle(monkeypatch):
    _flags(monkeypatch)
    _log_on(monkeypatch)
    broker, _ = _stack(monkeypatch)
    calls: list = []

    def reader():
        calls.append(len(broker.submitted))  # orders sent so far when read
        return True

    monkeypatch.setattr(main_orchestrator, "_kill_switch_active_now", reader)
    out: dict = {}
    asyncio.run(main_orchestrator._execute_broker_orders(
        pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]), dry_run=False,
        may_persist=lambda: True, cycle_id="cyc-s3", entry_candidates_out=out,
    ))
    assert calls == [0]
    assert out["kill_switch_active"] is True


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


def test_broker_step_hands_off_a_session_with_no_candidates(monkeypatch):
    """``candidates == []`` is a measured zero: it reaches RuleShadowStep (the
    study's run marker), unlike nothing published at all."""
    import shared.market_hours as mh

    async def fake_exec(final_df, dry_run, macro_dto=None, may_persist=None, cycle_id=None,
                        market_open=None, entry_candidates_out=None):
        entry_candidates_out.update(cycle_id="c0", decided_at=datetime(2026, 11, 25, 15, tzinfo=timezone.utc),
                                    candidates=[], kill_switch_active=False, open_at_start=[])

    monkeypatch.setattr(main_orchestrator, "_execute_broker_orders", fake_exec)
    monkeypatch.setattr(mh, "is_us_market_open_now", lambda now: True)
    monkeypatch.setattr(settings, "ADVISORY_ONLY", False)
    ctx = _ctx(dashboard_df=pd.DataFrame({"Symbol": ["AAA"], "Action Signal": ["HOLD"]}))
    asyncio.run(ps.BrokerExecutionStep().run(ctx))
    assert ctx.context_extras[ps._ENTRY_CANDIDATES_KEY]["candidates"] == []


def test_rule_shadow_step_passes_an_empty_candidate_list(monkeypatch):
    import execution.rule_shadow as rsh

    seen: dict = {}
    monkeypatch.setattr(rsh, "run_rule_shadow", lambda *, entry_candidates=None, **kw: seen.update(
        entry_candidates=entry_candidates) or {"ran": True})
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    cands = {"cycle_id": "c0", "decided_at": datetime(2026, 11, 25, 15, tzinfo=timezone.utc), "candidates": []}
    ctx = _ctx(dashboard_df=pd.DataFrame({"Symbol": ["AAA"], "Action Signal": ["HOLD"], "Price": [20.0]}))
    ctx.context_extras[ps._ENTRY_CANDIDATES_KEY] = cands
    ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY] = {
        "at": datetime(2026, 11, 25, 15, tzinfo=timezone.utc), "open": True}
    monkeypatch.setattr(ps, "should_persist", lambda c: True)
    asyncio.run(ps.RuleShadowStep().run(ctx))
    assert seen.get("entry_candidates") is cands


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


# ── Loop order, start-of-cycle holdings, kill switch ────────────────────────

def test_candidates_follow_the_loop_order_not_first_sighting():
    from data.entry_decision_store import EntryDecisionRecorder

    rec = EntryDecisionRecorder("c", datetime(2026, 11, 25, 15, tzinfo=timezone.utc))
    # The priority queue records the submitted name (AAA) at drain time,
    # after the rule-skipped one (BBB), although the loop processed AAA first.
    rec.record(symbol="BBB", outcome="skipped", reason="sector_cap")
    rec.record(symbol="AAA", outcome="taken", reason="submitted")
    out: dict = {}
    main_orchestrator._publish_entry_candidates(
        rec, out, loop_order=["AAA", "BBB"], open_at_start=["HELD"], kill_switch_active=False,
    )
    assert [c["symbol"] for c in out["candidates"]] == ["AAA", "BBB"]
    assert out["open_at_start"] == [{"symbol": "HELD", "entry_ts": None}]
    assert out["kill_switch_active"] is False


def test_unknown_holdings_and_kill_switch_are_published_as_unknown():
    from data.entry_decision_store import EntryDecisionRecorder

    rec = EntryDecisionRecorder("c", datetime(2026, 11, 25, 15, tzinfo=timezone.utc))
    rec.record(symbol="AAA", outcome="taken", reason="submitted")
    out: dict = {}
    main_orchestrator._publish_entry_candidates(rec, out, kill_switch_active=None)
    assert "open_at_start" not in out          # unknown, never an empty list
    assert out["kill_switch_active"] is None


def test_published_dict_carries_holdings_and_kill_switch_from_the_loop(monkeypatch):
    _flags(monkeypatch)
    _log_on(monkeypatch)
    _stack(monkeypatch)
    out: dict = {}
    asyncio.run(main_orchestrator._execute_broker_orders(
        pd.DataFrame([_row("AAA", "BUY", 0.05, 20.0, "Tech")]), dry_run=False,
        may_persist=lambda: True, cycle_id="cyc-s3", entry_candidates_out=out,
    ))
    assert out["kill_switch_active"] is False
    assert isinstance(out["open_at_start"], list)


def test_vix_only_kill_switch_with_the_macro_gate_off_is_not_a_veto(monkeypatch):
    monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", False)
    dto = SimpleNamespace(hmm_risk_on_probability=0.9, hmm_risk_off_block_threshold=0.8,
                          killSwitch=True, data_unavailable=False, market_regime="NEUTRAL")
    assert main_orchestrator._regime_veto_verdict({"Action Signal": "BUY"}, dto) is None
    recession = SimpleNamespace(**{**dto.__dict__, "market_regime": "RECESSION"})
    assert main_orchestrator._regime_veto_verdict({"Action Signal": "BUY"}, recession) == "macro_kill_switch"
    monkeypatch.setattr(settings, "MACRO_REGIME_GATE_ENABLED", True)
    assert main_orchestrator._regime_veto_verdict({"Action Signal": "BUY"}, dto) == "macro_kill_switch"


def test_entry_study_does_not_pause_under_the_priority_queue():
    """The candidates are published in loop order, so the queue no longer pauses S3."""
    from execution import rule_studies as rs

    s3 = rs.get_study("s3_entry_rules")
    live = dict(
        PAPER_PIPELINE_ATR_STOP_MULTIPLE=2.5, PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY=0,
        PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR=0, PAPER_PIPELINE_MAX_RUNUP_20D=0.0, PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS=0,
        HMM_BEAR_MIN_SIZE_MULTIPLIER=0.25, PAPER_PIPELINE_SKIP_REGIME_GATES=True,
        HMM_REGIME_GATE_MODE="size_down", ENTRY_DECISION_LOG_ENABLED=True,
        HMM_RISK_OFF_BLOCK_THRESHOLD=0.8, MACRO_REGIME_GATE_ENABLED=False, MAX_POSITION_WEIGHT=1.0,
    )
    assert rs.pause_reason(s3, SimpleNamespace(**live, EXECUTION_PRIORITY_QUEUE_ENABLED=True)) is None


def test_registered_arm_a_matches_the_deployed_control():
    """Arm A is the live control as deployed since 2026-11-25 (amendment 8: every entry cap off)."""
    from execution import rule_studies as rs

    a = rs.get_study("s3_entry_rules").entry_profiles["A"]
    assert (a.max_new_entries_per_day, a.max_positions_per_sector, a.max_runup_20d,
            a.regime_size_floor, a.regime_veto) == (None, None, None, 0.25, False)  # amendment 8: no caps


# ── RuleShadowStep reads the hand-off ───────────────────────────────────────

def test_rule_shadow_step_passes_the_candidates_to_the_runner(monkeypatch):
    import execution.rule_shadow as rsh

    seen: dict = {}

    def fake_run(**kw):
        seen.update(kw)
        return {"ran": True}

    monkeypatch.setattr(rsh, "run_rule_shadow", lambda *, entry_candidates=None, **kw: fake_run(
        entry_candidates=entry_candidates, **kw))
    monkeypatch.setattr(settings, "RULE_STUDIES_ENABLED", True)
    cands = {"cycle_id": "c1", "decided_at": datetime(2026, 11, 25, 15, tzinfo=timezone.utc),
             "candidates": [{"symbol": "AAA", "outcome": "taken"}]}
    ctx = _ctx(dashboard_df=pd.DataFrame({"Symbol": ["AAA"], "Action Signal": ["BUY"], "Price": [20.0]}))
    ctx.context_extras[ps._ENTRY_CANDIDATES_KEY] = cands
    ctx.context_extras[ps._BROKER_MARKET_CLOCK_KEY] = {
        "at": datetime(2026, 11, 25, 15, tzinfo=timezone.utc), "open": True}
    monkeypatch.setattr(ps, "should_persist", lambda c: True)
    asyncio.run(ps.RuleShadowStep().run(ctx))
    assert seen.get("entry_candidates") is cands
    assert ctx.context_extras.get("rule_shadow") == {"ran": True}
