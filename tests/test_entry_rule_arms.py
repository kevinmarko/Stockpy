"""Tests for execution/entry_rule_arms.py (S3 entry-rule arm simulator).

The arm-A golden test drives the REAL ``main_orchestrator._execute_broker_orders``
(the MockBroker stack of tests/test_paper_entry_rules.py) with the daily cap,
the sector cap and the run-up filter on, takes the candidates it publishes
(``entry_candidates_out``) and checks that arm A enters exactly the names the
live loop bought, in the same order effects.
"""
from __future__ import annotations

import asyncio
import copy
from datetime import datetime, timezone

import pandas as pd
import pytest

import main_orchestrator
from execution import entry_rule_arms as era
from execution.broker_base import OrderSide
from execution.rule_studies import EntryArmProfile, get_study

S3 = get_study("s3_entry_rules")
DECIDED = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)  # Wed 10:00 ET
MAXW = 0.10


def _cand(sym, outcome="taken", reason="submitted", *, sector="Tech", price=20.0, ew=0.02,
          kelly=None, rm=0.6, p=0.6, roc=0.01, regime=None, **kw):
    d = {
        "symbol": sym, "outcome": outcome, "reason": reason, "sector": sector,
        "decision_price": price, "effective_weight": ew,
        "kelly_target": ew if kelly is None else kelly,
        "regime_multiplier": rm, "hmm_risk_on_probability": p, "roc_20": roc,
        "rule_runup": None, "rule_earnings": "off", "rule_cooldown": "off", "rule_caps": None,
        "rule_regime": regime,
    }
    d.update(kw)
    return d


def _skip(sym, reason, **kw):
    kw.setdefault("ew", None)
    kw.setdefault("kelly", 0.03)
    return _cand(sym, "skipped", reason, **kw)


def _states(entries_today=0, open_symbols=()):
    return {a: era.ArmState(open_symbols=frozenset(open_symbols), entries_today=entries_today)
            for a in S3.arm_ids}


def _plan(cands, states=None, *, pre=(), rows=None, maxw=MAXW, **kw):
    return era.plan_entry_arm_legs(
        S3, cands, _states() if states is None else states, decided_at=DECIDED,
        pre_study_open_symbols=pre, rows_by_symbol=rows, max_position_weight=maxw, **kw,
    )


def _weights(plan, arm):
    return {leg["symbol"]: leg["weight"] for leg in plan.legs if leg["arm"] == arm}


# ---------------------------------------------------------------------------
# Arm A golden test against the live loop
# ---------------------------------------------------------------------------

@pytest.fixture
def live_cycle(monkeypatch):
    """One real _execute_broker_orders cycle with caps and run-up on.

    Held: HELD1 (Tech, sold this cycle on RISK REDUCE but counted at cycle
    start, like live) and HELD2 (Energy). One BUY already filled today.
    Kelly order: AAA(Tech) TTT(Tech) RUN(Health, run-up) MMM(no sector)
    BBB(Health) ZZZ(Energy). Live: AAA taken, TTT sector_cap, RUN run-up,
    MMM taken, BBB and ZZZ daily_entry_cap.
    """
    from tests.test_execute_broker_orders import _tagged_pos
    from tests.test_paper_entry_rules import _entries_today, _filters, _flags, _row, _stack

    _flags(monkeypatch, entries=3, sector=2)
    _filters(monkeypatch, runup=0.10)
    _entries_today(monkeypatch, 1)
    monkeypatch.setattr(main_orchestrator.settings, "ENTRY_DECISION_LOG_ENABLED", True, raising=False)
    pipe = main_orchestrator.PIPELINE_STRATEGY_ID
    broker, _ = _stack(monkeypatch, positions=[_tagged_pos("HELD1", 10.0, pipe), _tagged_pos("HELD2", 7.0, pipe)])
    rows = [
        _row("ZZZ", "BUY", 0.02, 10.0, "Energy", ROC_20=0.01, **{"Market Cap": 5e9}),
        _row("HELD1", "RISK REDUCE", 0.0, 50.0, "Tech", 2.0, ROC_20=0.0),
        _row("AAA", "STRONG BUY", 0.06, 20.0, "Tech", 1.5, ROC_20=0.02, **{"Market Cap": 3e12}),
        _row("TTT", "BUY", 0.05, 30.0, "Tech", ROC_20=0.03),
        _row("HOLDX", "HOLD", 0.04, 30.0, "Tech", ROC_20=0.0),
        _row("RUN", "BUY", 0.045, 15.0, "Health", ROC_20=0.25),
        _row("MMM", "BUY", 0.04, 40.0, None, ROC_20=0.0),
        _row("HELD2", "HOLD", 0.0, 10.0, "Energy", 50.0, ROC_20=0.0),
        _row("BBB", "BUY", 0.03, 5.0, "Health", ROC_20=0.05),
    ]
    out: dict = {}
    asyncio.run(main_orchestrator._execute_broker_orders(
        pd.DataFrame(rows), dry_run=False, may_persist=lambda: False, cycle_id="cyc-golden",
        entry_candidates_out=out,
    ))
    live_taken = [o.symbol for o in broker.submitted if o.side == OrderSide.BUY]
    rows_by_symbol = {}
    for r in rows:
        rows_by_symbol.setdefault(r["Symbol"].upper(), r)
    return out, live_taken, rows_by_symbol


def _golden_plan(live_cycle):
    out, _, rows = live_cycle
    return era.plan_entry_arm_legs(
        S3, out["candidates"], _states(entries_today=1), decided_at=out["decided_at"],
        pre_study_open_symbols=["HELD1", "HELD2"], rows_by_symbol=rows, max_position_weight=MAXW,
    )


def test_live_cycle_exercises_both_caps_and_the_runup_rule(live_cycle):
    out, live_taken, _ = live_cycle
    reasons = {c["symbol"]: (c["outcome"], c["reason"]) for c in out["candidates"]}
    assert live_taken == ["AAA", "MMM"]
    assert reasons["TTT"] == ("skipped", "sector_cap")
    assert reasons["RUN"] == ("skipped", "runup_20d_above_max")
    assert reasons["BBB"] == ("skipped", "daily_entry_cap")
    assert reasons["ZZZ"] == ("skipped", "daily_entry_cap")


def test_arm_a_reproduces_the_live_taken_set(live_cycle):
    out, live_taken, _ = live_cycle
    plan = _golden_plan(live_cycle)
    assert plan.error is None
    assert plan.entered("A") == live_taken
    # Every live skip by a varied rule is the same skip in arm A.
    for c in out["candidates"]:
        if c["outcome"] == "skipped":
            assert plan.decisions["A"][c["symbol"]] == c["reason"]
    # Arm A's weights are the live sizing weights (its regime level is live's).
    assert _weights(plan, "A") == {"AAA": pytest.approx(0.06), "MMM": pytest.approx(0.04)}


def test_golden_leg_fields(live_cycle):
    out, _, _ = live_cycle
    plan = _golden_plan(live_cycle)
    aaa = next(leg for leg in plan.legs if leg["arm"] == "A" and leg["symbol"] == "AAA")
    assert aaa["source_entry_ts"] == out["decided_at"].astimezone(timezone.utc)
    assert aaa["source_entry_price"] == 20.0
    assert aaa["atr_multiple"] == 2.5 and aaa["entry_atr"] == 1.5
    assert aaa["atr_source"] == era.ATR_SOURCE_DECISION_ROW and aaa["market_cap"] == 3e12
    assert aaa["study_id"] == "s3_entry_rules" and aaa["qty"] is None


def test_arm_b_takes_the_cap_skipped_names(live_cycle):
    plan = _golden_plan(live_cycle)
    assert plan.entered("B") == ["AAA", "TTT", "MMM", "BBB", "ZZZ"]
    assert plan.decisions["B"]["RUN"] == "runup_20d_above_max"
    # A cap-skipped name never reached sizing: its weight is its Kelly Target.
    assert _weights(plan, "B")["TTT"] == pytest.approx(0.05)


def test_arm_c_takes_the_runup_skipped_name_and_the_order_effect_follows(live_cycle):
    plan = _golden_plan(live_cycle)
    # RUN now spends the last daily slot, so MMM (taken live) is daily-capped.
    assert plan.entered("C") == ["AAA", "RUN"]
    assert plan.decisions["C"]["TTT"] == "sector_cap"
    assert plan.decisions["C"]["MMM"] == "daily_entry_cap"


# ---------------------------------------------------------------------------
# Regime levels (arms D, E) -- worked numbers
# ---------------------------------------------------------------------------

def test_weights_with_a_measured_p_above_the_floor():
    plan = _plan([_cand("X", ew=0.02, rm=0.4, p=0.4)])
    assert _weights(plan, "A")["X"] == pytest.approx(0.02)
    assert _weights(plan, "D")["X"] == pytest.approx(0.02 * 0.5 / 0.4)   # 0.025
    assert _weights(plan, "E")["X"] == pytest.approx(0.02 * 1.0 / 0.4)   # 0.05
    assert _weights(plan, "F")["X"] == pytest.approx(0.02)


def test_weights_with_p_below_the_live_floor():
    # p = 0.10 was floored at 0.25 live.
    plan = _plan([_cand("X", ew=0.01, rm=0.25, p=0.10)])
    assert _weights(plan, "A")["X"] == pytest.approx(0.01)
    assert _weights(plan, "D")["X"] == pytest.approx(0.01 * 0.5 / 0.25)  # 0.02
    assert _weights(plan, "E")["X"] == pytest.approx(0.01 * 1.0 / 0.25)  # 0.04


def test_weights_with_p_unmeasured_at_the_floor_infer_p_below_it():
    plan = _plan([_cand("X", ew=0.01, rm=0.25, p=None)])
    assert _weights(plan, "D")["X"] == pytest.approx(0.02)
    assert _weights(plan, "E")["X"] == pytest.approx(0.04)


def test_weights_with_p_unmeasured_above_the_floor_read_p_from_the_multiplier():
    plan = _plan([_cand("X", ew=0.012, rm=0.6, p=None)])
    assert _weights(plan, "D")["X"] == pytest.approx(0.012)               # max(0.5, 0.6) / 0.6
    assert _weights(plan, "E")["X"] == pytest.approx(0.012 / 0.6)


def test_weights_are_clamped_to_max_position_weight():
    plan = _plan([_cand("X", ew=0.05, rm=0.25, p=0.1)], maxw=0.1)
    assert _weights(plan, "A")["X"] == pytest.approx(0.05)
    assert _weights(plan, "E")["X"] == pytest.approx(0.1)  # 0.2 clamped


def test_unmeasured_regime_multiplier_blocks_only_the_rescaled_arms():
    plan = _plan([_cand("X", ew=0.02, rm=None, p=None)])
    assert plan.entered("A") == ["X"] and plan.entered("F") == ["X"]
    assert plan.decisions["D"]["X"] == era.SKIP_REGIME_MULTIPLIER_UNMEASURED
    assert plan.decisions["E"]["X"] == era.SKIP_REGIME_MULTIPLIER_UNMEASURED


def test_arm_floor_below_the_live_floor_with_p_unmeasured_opens_nothing():
    prof = EntryArmProfile(3, 2, 0.10, 0.10, False)
    w, why = era.arm_weight(_cand("X", ew=0.02, rm=0.25, p=None), prof, live_floor=0.25,
                            max_position_weight=MAXW)
    assert w is None and why == era.SKIP_REGIME_P_UNMEASURED
    w, why = era.arm_weight(_cand("X", ew=0.02, rm=0.25, p=0.2), prof, live_floor=0.25,
                            max_position_weight=MAXW)
    assert why is None and w == pytest.approx(0.02 * 0.2 / 0.25)


# ---------------------------------------------------------------------------
# Regime veto (arm F)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("verdict,expected", [
    ("hmm_regime", "regime_veto:hmm_regime"),
    ("macro_kill_switch", "regime_veto:macro_kill_switch"),
    ("unavailable", era.SKIP_REGIME_UNAVAILABLE),
    ("error", era.SKIP_REGIME_UNAVAILABLE),
    ("not_evaluated", era.SKIP_REGIME_UNAVAILABLE),
    (None, None),
    ("off", None),
])
def test_arm_f_regime_veto(verdict, expected):
    plan = _plan([_cand("X", regime=verdict)])
    assert plan.decisions["F"]["X"] == expected
    assert plan.entered("A") == ["X"]  # the other arms ignore the regime verdict


def test_arm_f_blocks_when_the_verdict_is_missing():
    c = _cand("X")
    del c["rule_regime"]
    plan = _plan([c])
    assert plan.decisions["F"]["X"] == era.SKIP_REGIME_UNAVAILABLE
    assert plan.entered("A") == ["X"]


def test_a_vetoed_name_spends_no_cap_slot():
    cands = [_cand("V", regime="hmm_regime", sector="S1"), _cand("X", sector="S2"),
             _cand("Y", sector="S3"), _cand("Z", sector="S4")]
    plan = _plan(cands)
    assert plan.entered("F") == ["X", "Y", "Z"]
    assert plan.entered("A") == ["V", "X", "Y"]
    assert plan.decisions["A"]["Z"] == "daily_entry_cap"


# ---------------------------------------------------------------------------
# Shared rules, unmeasured inputs, live skips
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("reason", [
    "stop_reentry_cooldown", "earnings_within_blackout", "earnings_date_unavailable",
    "entry_rules_error", "stop_cooldown_unavailable", "kill_switch", "cycle_error",
    "risk_gate:max_heat", "risk_gate:hmm_regime", "rejected:rejected", "unsizable",
    "kelly_nonpositive", "kelly_unmeasured", "probe_gross_cap", "sleeve_short_cash",
    "order_error", "submit_error",
])
def test_non_varied_live_skips_open_nothing_in_any_arm(reason):
    plan = _plan([_skip("X", reason, ew=0.02)])
    assert plan.legs == []
    for arm in S3.arm_ids:
        assert plan.decisions[arm]["X"] == f"live:{reason}"
        assert plan.skipped[arm] == {f"live:{reason}": 1}


def test_entry_count_unavailable_blocks_only_arms_with_a_daily_cap():
    plan = _plan([_skip("X", "entry_count_unavailable")])
    assert plan.entered("B") == ["X"]
    for arm in "ACDEF":
        assert plan.decisions[arm]["X"] == "entry_count_unavailable"


def test_unknown_outcome_is_a_bad_candidate():
    plan = _plan([_cand("X", outcome="maybe")])
    assert plan.legs == [] and plan.decisions["A"]["X"] == era.SKIP_BAD_CANDIDATE


@pytest.mark.parametrize("price", [None, 0.0, -1.0, float("nan"), float("inf"), "x"])
def test_unmeasured_price_opens_nothing(price):
    plan = _plan([_cand("X", price=price)])
    assert plan.legs == []
    assert {plan.decisions[a]["X"] for a in S3.arm_ids} == {era.SKIP_PRICE_UNMEASURED}


@pytest.mark.parametrize("ew,kelly", [(None, 0.0), (None, None), (None, float("nan")),
                                      (0.0, 0.0), (float("nan"), -0.1)])
def test_unmeasured_weight_opens_nothing(ew, kelly):
    plan = _plan([_skip("X", "sector_cap", ew=ew, kelly=kelly)])
    assert plan.legs == []
    assert plan.decisions["B"]["X"] == era.SKIP_WEIGHT_UNMEASURED


def test_runup_unmeasured_fails_closed_unless_the_arm_has_no_runup_cap():
    plan = _plan([_skip("X", "runup_20d_unavailable", roc=None)])
    assert plan.entered("C") == ["X"]
    for arm in "ABDEF":
        assert plan.decisions[arm]["X"] == "runup_20d_unavailable"


# ---------------------------------------------------------------------------
# Path dependence and arm state
# ---------------------------------------------------------------------------

def test_daily_count_comes_from_the_arms_own_session_legs():
    cands = [_cand(s, sector=f"S{i}") for i, s in enumerate("XYZ")]
    plan = _plan(cands, _states(entries_today=2))
    assert plan.entered("A") == ["X"]
    assert plan.decisions["A"]["Y"] == "daily_entry_cap"
    assert plan.entered("B") == ["X", "Y", "Z"]


def test_sector_count_is_arm_open_legs_plus_pre_study_positions_counted_once():
    rows = {"OLD": {"sector": "Tech"}, "LEG": {"sector": "Tech"}}
    cands = [_cand("N1", sector="Tech"), _cand("N2", sector="Health")]
    # OLD pre-study + LEG open in the arm: Tech is full for capped arms.
    plan = _plan(cands, _states(open_symbols=["LEG"]), pre=["OLD"], rows=rows)
    assert plan.decisions["A"]["N1"] == "sector_cap" and plan.entered("A") == ["N2"]
    assert plan.entered("B") == ["N1", "N2"]
    # A symbol both pre-study and open in the arm counts once.
    plan = _plan(cands, _states(open_symbols=["OLD"]), pre=["OLD"], rows=rows)
    assert plan.entered("A") == ["N1", "N2"]


def test_open_symbol_without_a_row_counts_as_unknown_sector():
    plan = _plan([_cand("N1", sector=None)], _states(open_symbols=["GONE"]), pre=["GONE2"])
    assert plan.decisions["A"]["N1"] == "sector_cap"


def test_already_open_in_the_arm_is_not_re_entered():
    plan = _plan([_cand("X")], {**_states(), "B": era.ArmState(frozenset({"X"}), 0)})
    assert plan.entered("A") == ["X"] and plan.decisions["B"]["X"] == era.SKIP_ALREADY_OPEN


def test_changing_later_candidates_never_changes_earlier_decisions():
    base = [
        _cand("A1", sector="Tech"), _skip("A2", "sector_cap", sector="Tech"),
        _skip("A3", "runup_20d_above_max", roc=0.3, sector="Health"),
        _cand("A4", sector="Energy", regime="hmm_regime"),
        _skip("A5", "daily_entry_cap", sector="Utilities"),
        _skip("A6", "daily_entry_cap", sector="Tech"),
    ]
    k = 3
    ref = _plan(base)
    mutated = copy.deepcopy(base)
    for c in mutated[k:]:
        c.update(outcome="taken", reason="submitted", roc_20=0.9, sector="Tech",
                 effective_weight=0.09, decision_price=None, rule_regime="unavailable")
    mutated.append(_cand("NEW", sector="Tech"))
    alt = _plan(mutated)
    for arm in S3.arm_ids:
        early = [c["symbol"] for c in base[:k]]
        assert [ref.decisions[arm][s] for s in early] == [alt.decisions[arm][s] for s in early]
        assert ({s: w for s, w in _weights(ref, arm).items() if s in early}
                == {s: w for s, w in _weights(alt, arm).items() if s in early})


def test_deterministic():
    cands = [_cand("X"), _skip("Y", "sector_cap"), _skip("Z", "runup_20d_above_max", roc=0.5)]
    a, b = _plan(cands), _plan(copy.deepcopy(cands))
    assert a.legs == b.legs and a.decisions == b.decisions and a.skipped == b.skipped


# ---------------------------------------------------------------------------
# Never raises
# ---------------------------------------------------------------------------

def test_garbage_candidates_are_skipped_not_raised():
    plan = _plan([None, "x", {}, {"symbol": ""}, _cand("OK"), _cand("ok")])
    assert plan.error is None
    assert plan.entered("A") == ["OK"]
    assert plan.skipped["A"][era.SKIP_BAD_CANDIDATE] == 4
    assert plan.skipped["A"][era.SKIP_DUPLICATE] == 1


def test_missing_arm_state_fails_that_arm_closed():
    states = _states()
    del states["B"]
    plan = _plan([_cand("X")], states)
    assert plan.entered("A") == ["X"]
    assert plan.decisions["B"]["X"] == era.SKIP_ARM_STATE_UNAVAILABLE


@pytest.mark.parametrize("bad", [None, float("nan"), 0.0, -1.0, "x"])
def test_unusable_max_position_weight_opens_nothing(bad, monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "MAX_POSITION_WEIGHT", float("nan"), raising=False)
    plan = _plan([_cand("X")], maxw=bad)
    assert plan.legs == []
    assert plan.decisions["A"]["X"] == era.SKIP_MAX_WEIGHT_UNAVAILABLE


def test_unusable_decided_at_is_an_error_not_a_raise():
    plan = era.plan_entry_arm_legs(S3, [_cand("X")], _states(), decided_at=None, max_position_weight=MAXW)
    assert plan.legs == [] and plan.error == "decided_at_unavailable"


def test_a_failing_rule_helper_fails_closed(monkeypatch):
    from execution import paper_entry_rules

    def boom(*a, **k):
        raise RuntimeError("runup broke")

    monkeypatch.setattr(paper_entry_rules, "runup_reason", boom)
    plan = _plan([_cand("X")])
    assert plan.entered("C") == ["X"]  # C has no run-up cap: never calls it
    assert plan.decisions["A"]["X"] == era.SKIP_ERROR


# ---------------------------------------------------------------------------
# arm_states_from_legs
# ---------------------------------------------------------------------------

def test_arm_states_from_legs():
    from shared.market_hours import et_session_date

    ts = lambda h: pd.Timestamp(datetime(2026, 11, 25, h, 0, tzinfo=timezone.utc))  # noqa: E731
    yday = pd.Timestamp(datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc))
    all_legs = pd.DataFrame([
        {"study_id": "s3_entry_rules", "arm": "A", "symbol": "x", "source_entry_ts": ts(14), "status": "open"},
        {"study_id": "s3_entry_rules", "arm": "A", "symbol": "Y", "source_entry_ts": ts(14), "status": "closed"},
        {"study_id": "s3_entry_rules", "arm": "A", "symbol": "OLD", "source_entry_ts": yday, "status": "open"},
        {"study_id": "s3_entry_rules", "arm": "B", "symbol": "Z", "source_entry_ts": ts(15), "status": "open"},
        {"study_id": "s2_atr_stop", "arm": "A", "symbol": "S2", "source_entry_ts": ts(14), "status": "open"},
    ])
    open_legs = all_legs[all_legs["status"] == "open"]
    st = era.arm_states_from_legs(S3, open_legs, all_legs, session_date=et_session_date(DECIDED),
                                  exclude_source_ts=ts(15).to_pydatetime())
    assert st["A"].entries_today == 2 and st["A"].open_symbols == frozenset({"X", "OLD"})
    # B's only leg is this cycle's own decision time: excluded (idempotent re-plan).
    assert st["B"] == era.ArmState(frozenset(), 0)
    assert set(st) == set(S3.arm_ids)
    empty = era.arm_states_from_legs(S3, pd.DataFrame(), pd.DataFrame(), session_date=et_session_date(DECIDED))
    assert all(v == era.ArmState() for v in empty.values())


def test_varied_reasons_match_paper_entry_rules():
    from execution import paper_entry_rules as r

    assert era.RUNUP_REASONS == {r.SKIP_RUNUP_ABOVE_MAX, r.SKIP_RUNUP_UNAVAILABLE}
    assert era.CAP_REASONS == {r.SKIP_DAILY_ENTRY_CAP, r.SKIP_SECTOR_CAP}
    assert era.ENTRY_COUNT_UNAVAILABLE == r.SKIP_ENTRY_COUNT_UNAVAILABLE


def test_cooldown_constants_match_their_sources():
    from execution import rule_shadow
    from execution.trade_context import STOP_ATR_CLOSE_REASON

    assert era.STOP_ATR_CLOSE_REASON == STOP_ATR_CLOSE_REASON == rule_shadow.STOP_ATR_CLOSE_REASON
    # The live loop's cooldown skip string (main_orchestrator / rule_cooldown verdict).
    import inspect

    import main_orchestrator
    assert f'"{era.SKIP_STOP_REENTRY_COOLDOWN}"' in inspect.getsource(main_orchestrator._execute_broker_orders)


# ---------------------------------------------------------------------------
# The arm's own stop re-entry cooldown
# ---------------------------------------------------------------------------

def test_arm_own_cooldown_skips_only_in_that_arm():
    states = {**_states(), "C": era.ArmState(frozenset(), 0, frozenset({"X"}))}
    plan = _plan([_cand("X"), _cand("Y", sector="Health")], states)
    assert plan.decisions["C"]["X"] == "stop_reentry_cooldown"
    assert plan.entered("C") == ["Y"]
    assert plan.entered("A") == ["X", "Y"]


def test_arm_cooldown_spends_no_cap_slot():
    cands = [_cand("X", sector="S1"), _cand("Y", sector="S2"), _cand("Z", sector="S3"), _cand("W", sector="S4")]
    states = {**_states(), "A": era.ArmState(frozenset(), 0, frozenset({"X"}))}
    plan = _plan(cands, states)
    assert plan.entered("A") == ["Y", "Z", "W"]


def test_arm_cooldown_applies_to_names_taken_live_too():
    # The arm stopped out of X on its own leg; live never held X (cap-skipped
    # earlier), now takes it. Arm B must not re-buy inside its cooldown.
    states = {**_states(), "B": era.ArmState(frozenset(), 0, frozenset({"X"}))}
    plan = _plan([_cand("X")], states)
    assert plan.decisions["B"]["X"] == "stop_reentry_cooldown"


def test_arm_states_cooldown_from_own_stopped_legs_in_window():
    from execution.paper_entry_rules import cooldown_since_utc
    from shared.market_hours import et_session_date

    def leg(arm, sym, reason, exit_day, status="closed"):
        return {"study_id": "s3_entry_rules", "arm": arm, "symbol": sym, "status": status,
                "source_entry_ts": pd.Timestamp(datetime(2026, 11, 20, 15, tzinfo=timezone.utc)),
                "close_reason": reason,
                "exit_ts": (pd.Timestamp(datetime(2026, 11, exit_day, 15, tzinfo=timezone.utc))
                            if exit_day else pd.NaT)}

    all_legs = pd.DataFrame([
        leg("B", "in", "stop_atr", 24),           # inside a 5-day window from 11-25
        leg("B", "old", "stop_atr", 19),          # before the window
        leg("B", "sig", "signal_sell", 24),       # not a stop
        leg("C", "cx", "stop_atr", 25),
        leg("A", "op", None, None, status="open"),
        {**leg("B", "s2", "stop_atr", 24), "study_id": "s2_atr_stop"},
    ])
    since = cooldown_since_utc(DECIDED, 5)  # start of ET 11-20
    st = era.arm_states_from_legs(S3, all_legs[all_legs["status"] == "open"], all_legs,
                                  session_date=et_session_date(DECIDED), cooldown_since=since)
    assert st["B"].cooldown_symbols == frozenset({"IN"})
    assert st["C"].cooldown_symbols == frozenset({"CX"})
    assert st["A"].cooldown_symbols == frozenset()
    since1 = cooldown_since_utc(DECIDED, 1)  # start of ET 11-24
    st = era.arm_states_from_legs(S3, None, all_legs, session_date=et_session_date(DECIDED),
                                  cooldown_since=since1)
    assert st["B"].cooldown_symbols == frozenset({"IN"})
    none = era.arm_states_from_legs(S3, None, all_legs, session_date=et_session_date(DECIDED))
    assert all(v.cooldown_symbols == frozenset() for v in none.values())
