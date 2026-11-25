"""tests/test_s3_arm_h_earnings_blackout.py

S3 arm H (amendment 8, pre-registered before the re-base instant): arm A, no
caps, plus the 5-day earnings blackout. H prices the rule exactly as live
would:

* live's own blackout is off, so the paper loop computes each BUY candidate's
  would-withhold verdict at H's window with ``paper_entry_rules``'s check and
  logs it as ``rule_earnings`` without acting on it (orders unchanged);
* H's shadow legs and its paper sleeve read that logged verdict through the
  shared planner (``entry_rule_arms._decide_one``), so shadow, sleeve and
  live agree;
* earnings in 0..5 calendar days (ET) withholds, 6+ passes;
* no fresh earnings row, or an unreadable earnings table, withholds
  (``earnings_date_unavailable``, the live rule's own fail closed); a verdict
  live could not compute withholds as H's own ``earnings_verdict_unavailable``.
  Neither stops any other arm.
"""
from __future__ import annotations

from dataclasses import replace
from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

import execution.entry_rule_arms as era
import execution.rule_studies as rs
import main_orchestrator
from execution import paper_entry_rules as rules
from tests.test_entry_decision_orchestrator_hooks import _go as _go_live
from tests.test_entry_decision_orchestrator_hooks import _log, _one, _rows
from tests.test_paper_entry_rules import _earnings, _filters, _flags, _fresh, _in_days, _row, _stack
from tests.test_rule_arm_sleeves import _FakeBroker, _sleeve, paper_env, wall  # noqa: F401 -- fixtures
from tests.test_s3_rebase_sleeve_parity import (

    RUN_S3,
    _buys,
    _cand,
    _go,
    _plan,
    _register,
    _rows as _arm_rows,
)

NOW = datetime(2026, 11, 26, 18, 0, tzinfo=timezone.utc)  # 13:00 ET
TODAY = NOW.astimezone(rules.ET).date()


def _verdict(offset=None, *, info="fresh", days=5):
    """``rule_earnings`` as the live loop logs it for one candidate."""
    if info == "fresh":
        info_map = {"X": {"next_date": (TODAY + timedelta(days=offset)).isoformat(),
                          "fetched_at": (NOW - timedelta(hours=2)).isoformat()}}
    else:
        info_map = {}  # no row / an unreadable table
    out = main_orchestrator._all_entry_rule_verdicts(
        rules, {"Symbol": "X"}, "X", cooldown_days=0, cooldown_symbols=set(),
        earnings_blackout_days=days, earnings_info=info_map, earnings_today_et=TODAY, now=NOW,
        max_runup_20d=0.0, entry_budget=None, caps_on=False,
    )
    return out["rule_earnings"]


# ---------------------------------------------------------------------------
# 1. The registry: H is A plus a 5-day blackout, and the live window is H's
# ---------------------------------------------------------------------------

def test_h_is_a_plus_a_five_day_blackout():
    s3 = rs.get_study("s3_entry_rules")
    a, h = s3.entry_profiles["A"], s3.entry_profiles["H"]
    assert replace(h, earnings_blackout_days=None) == a and h.earnings_blackout_days == 5
    assert all(p.earnings_blackout_days is None for arm, p in s3.entry_profiles.items() if arm != "H")
    assert rs.earnings_observation_days() == 5


# ---------------------------------------------------------------------------
# 2. The verdict: 0..5 days withholds, 6+ passes, unknown fails closed
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("offset,withheld", [(-1, False), (0, True), (3, True), (5, True), (6, False), (30, False)])
def test_h_withholds_earnings_in_0_to_5_days_and_passes_6_plus(offset, withheld):
    v = _verdict(offset)
    assert v == (rules.SKIP_EARNINGS_WITHIN_BLACKOUT if withheld else None)
    cand = {**_cand("X", 0.03), "rule_earnings": v}
    plan = _plan(RUN_S3, [cand], _arm_rows([cand]))
    assert plan.entered("A") == ["X"]  # the control never applies it
    assert plan.entered("H") == ([] if withheld else ["X"])


@pytest.mark.parametrize("value,reason", [
    (None, None),
    (rules.SKIP_EARNINGS_WITHIN_BLACKOUT, rules.SKIP_EARNINGS_WITHIN_BLACKOUT),
    (rules.SKIP_EARNINGS_DATE_UNAVAILABLE, rules.SKIP_EARNINGS_DATE_UNAVAILABLE),
    ("off", era.SKIP_EARNINGS_VERDICT_UNAVAILABLE),
    ("error", era.SKIP_EARNINGS_VERDICT_UNAVAILABLE),
    ("not_evaluated", era.SKIP_EARNINGS_VERDICT_UNAVAILABLE),
    ("something_new", era.SKIP_EARNINGS_VERDICT_UNAVAILABLE),
])
def test_verdict_mapping_never_guesses(value, reason):
    assert era.earnings_verdict_reason({"rule_earnings": value}) == reason


def test_a_candidate_without_the_column_fails_closed():
    assert era.earnings_verdict_reason({}) == era.SKIP_EARNINGS_VERDICT_UNAVAILABLE


def test_unreadable_earnings_table_withholds_h_only():
    v = _verdict(info="missing")
    assert v == rules.SKIP_EARNINGS_DATE_UNAVAILABLE
    cands = [{**_cand("UNK", 0.03, sector="Energy"), "rule_earnings": v},
             {**_cand("ERR", 0.02, sector="Health"), "rule_earnings": "error"},
             {**_cand("OK", 0.01), "rule_earnings": None}]
    plan = _plan(RUN_S3, cands, _arm_rows(cands))
    assert plan.entered("H") == ["OK"]
    for arm in "ABCDEG":  # (F's veto reads regime inputs this fixture leaves out)
        assert set(plan.entered(arm)) == {"UNK", "ERR", "OK"}, arm


# ---------------------------------------------------------------------------
# 3. Live: the verdict is computed and logged while the blackout is off,
#    never acted on
# ---------------------------------------------------------------------------

def _live_two(monkeypatch, earnings):
    _flags(monkeypatch)  # every live rule off (ATR stop too): only the observation turns the gate on
    _filters(monkeypatch, blackout=0)
    _log(monkeypatch)
    calls = []
    _earnings(monkeypatch, earnings, calls)
    broker, _ = _stack(monkeypatch)
    _go_live(pd.DataFrame([_row("ERN", "BUY", 0.05, 10.0), _row("OK", "BUY", 0.04, 10.0)]))
    return broker, calls


def test_live_logs_the_would_withhold_verdict_and_still_buys(monkeypatch):
    broker, calls = _live_two(monkeypatch, {"ERN": _fresh(_in_days(2)), "OK": _fresh(_in_days(30))})
    assert sorted(o.symbol for o in broker.submitted) == ["ERN", "OK"]  # live is unaffected
    assert len(calls) == 1 and calls[0][0] == ["ERN", "OK"]
    rows = _rows()
    assert _one(rows, "ERN")["rule_earnings"] == rules.SKIP_EARNINGS_WITHIN_BLACKOUT
    ok = _one(rows, "OK")["rule_earnings"]
    assert ok is None or pd.isna(ok)
    assert _one(rows, "ERN")["outcome"] == "taken"


def test_live_unreadable_earnings_is_logged_unavailable_and_live_still_buys(monkeypatch):
    broker, _ = _live_two(monkeypatch, RuntimeError("database is locked"))
    assert sorted(o.symbol for o in broker.submitted) == ["ERN", "OK"]
    rows = _rows()
    for sym in ("ERN", "OK"):
        assert _one(rows, sym)["rule_earnings"] == rules.SKIP_EARNINGS_DATE_UNAVAILABLE


def test_live_without_an_arm_testing_it_does_not_read_earnings(monkeypatch):
    s3 = rs.get_study("s3_entry_rules")
    no_h = replace(s3, arms={k: v for k, v in s3.arms.items() if k != "H"},
                   entry_profiles={k: v for k, v in s3.entry_profiles.items() if k != "H"})
    monkeypatch.setattr(rs, "RULE_STUDIES", tuple(no_h if s.study_id == s3.study_id else s
                                                  for s in rs.RULE_STUDIES))
    broker, calls = _live_two(monkeypatch, {"ERN": _fresh(_in_days(2))})
    assert calls == [] and len(broker.submitted) == 2
    assert _one(_rows(), "ERN")["rule_earnings"] == "off"


def test_live_blackout_on_is_still_the_live_rule(monkeypatch):
    # With live's own blackout on (the study then pauses), the verdict is live's.
    _flags(monkeypatch)
    _filters(monkeypatch, blackout=3)
    _log(monkeypatch)
    _earnings(monkeypatch, {"ERN": _fresh(_in_days(2)), "OK": _fresh(_in_days(4))})
    broker, _ = _stack(monkeypatch)
    _go_live(pd.DataFrame([_row("ERN", "BUY", 0.05, 10.0), _row("OK", "BUY", 0.04, 10.0)]))
    assert [o.symbol for o in broker.submitted] == ["OK"]  # 4 days > live's 3
    ok = _one(_rows(), "OK")["rule_earnings"]
    assert ok is None or pd.isna(ok)


# ---------------------------------------------------------------------------
# 4. Shadow / sleeve parity for H
# ---------------------------------------------------------------------------

def test_h_sleeve_enters_exactly_the_shadow_arms_names(paper_env, monkeypatch, wall):
    _register(monkeypatch)
    cands = [
        {**_cand("IN", 0.05), "rule_earnings": rules.SKIP_EARNINGS_WITHIN_BLACKOUT},
        {**_cand("OUT", 0.04), "rule_earnings": None},
        {**_cand("UNK", 0.03), "rule_earnings": rules.SKIP_EARNINGS_DATE_UNAVAILABLE},
        {**_cand("ERR", 0.02), "rule_earnings": "error"},
        {**_cand("OUT2", 0.01), "rule_earnings": None},
    ]
    rows = _arm_rows(cands)
    shadow = _plan(RUN_S3, cands, rows)
    assert shadow.entered("H") == ["OUT", "OUT2"]
    broker = _FakeBroker({c["symbol"]: c["decision_price"] for c in cands})
    report = _go(monkeypatch, wall, broker, cands, rows)
    assert report.ran, report.reason
    assert _buys(broker, "H") == shadow.entered("H")
    assert _buys(broker, "A") == shadow.entered("A") == ["IN", "OUT", "UNK", "ERR", "OUT2"]
    h = _sleeve(report, "H")
    assert h["skips"].get(rules.SKIP_EARNINGS_WITHIN_BLACKOUT) == 1
    assert h["skips"].get(rules.SKIP_EARNINGS_DATE_UNAVAILABLE) == 1
    assert h["skips"].get(era.SKIP_EARNINGS_VERDICT_UNAVAILABLE) == 1
