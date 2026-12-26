"""Tests for execution/lab_eligibility.py (paper lab phase 2, C1 PR 1).

Which lab arms paper-trade, read once from the frozen backtest reads: the gate
only (lab_README rule 4; operator answer 1 of 2026-11-27). Files only: no
network, no database.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from execution import lab_eligibility as le
from execution.lab_registry import EQUAL_WEIGHT_SLEEVE_ID, RANDOM_CONTROL_SLEEVE_ID
from validation.lab_stats import LAB_GATE_BASIS

PAPER_START = date(2027, 1, 4)
NOW = datetime(2027, 1, 1, 7, 30, tzinfo=timezone.utc)  # 02:30 ET, the Dec 31 night pass
PINNED = date(2026, 12, 31)


def weekdays(d: date):
    """A holiday calendar for the tests: weekdays, minus 2027-01-01."""
    return d.weekday() < 5 and d != date(2027, 1, 1)


def _gate(ok=True, **kw):
    g = {"deployable": ok, "gate_basis": LAB_GATE_BASIS, "dsr": 0.97, "sharpe": 0.8}
    g.update(kw)
    return g


ARMS = {
    "l1_momentum": ("raw", "managed"),
    "l3_quality": ("multifactor", "quality"),
    "l5_short_term_reversal": ("losers",),
    "l6_low_volatility": ("low_vol",),
    "l7_earnings_drift": ("all_reporters", "top_surprise"),
    "l8_value": ("cheap",),
    "l4_etf_trend": ("sixty_forty", "trend"),
    "l2_ml_ranker": ("blend", "gbm"),
    "l17_low_turnover_reversal": ("patient_losers",),
}


def freeze(out: Path, group: str, gate: dict, *, frozen_on: str = "2026-12-10T08:00:00+00:00",
           log: bool = True, p: float = 0.001):
    path = out / "lab_studies" / f"{group}_backtest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"study": group, "gate": gate,
                                "primary_read": {"d_t": {"p_better": p}}}), encoding="utf-8")
    if log:
        with open(out / "lab_studies" / "lab_guards_log.jsonl", "a", encoding="utf-8") as fh:
            fh.write(json.dumps({"at": frozen_on, "trigger": f"{group} frozen", "guards": {}}) + "\n")
    return path


def all_pass(group: str, **over):
    g = {a: _gate() for a in ARMS[group]}
    if group in ("l5_short_term_reversal", "l6_low_volatility", "l8_value"):
        g["equal_weight"] = _gate()
    if group in ("l7_earnings_drift", "l8_value"):
        pass  # their reads never gate the random control (lab plan PR 4)
    elif group != "l3_quality":
        g["control"] = _gate()
    else:
        g["control"] = _gate(False)  # L3's quarterly random book: never counted for lab/control/random
    g.update(over)
    return g


def decide(out, pinned=PINNED, now=NOW, **kw):
    return le.decide_all(out, pinned_end=pinned, now_utc=now, paper_start=PAPER_START,
                         is_trading_day=weekdays, **kw)


def rec(out, group):
    return json.loads(le.group_path(out, group).read_text())


@pytest.fixture()
def out(tmp_path):
    return tmp_path / "out"


# ---------------------------------------------------------------------------
# The gate fields
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("gate, ok", [
    (_gate(), True),
    (_gate(False), False),
    (_gate("true"), False),            # strict bool only
    (_gate(1), False),
    ({"deployable": True}, False),     # no lab gate_basis: a plain harness verdict
    (_gate(gate_basis="harness"), False),
    (_gate(error="boom"), False),
    (None, False),
])
def test_arm_gate_reads_the_fields_strictly(gate, ok):
    rep = {"gate": {"raw": gate} if gate is not None else {}}
    assert le.arm_gate(rep, "raw")["passes"] is ok


def test_registry_arms_are_the_reads_gate_keys():
    for group, arms in ARMS.items():
        st = le.study_by_group(group)
        assert tuple(a.arm for a in st.arms) == arms
    assert set(le.LIVE_GROUPS) == set(ARMS)


# ---------------------------------------------------------------------------
# Deciding
# ---------------------------------------------------------------------------

def test_no_read_waits_and_writes_nothing(out):
    assert decide(out) == []
    assert not le.eligibility_dir(out).exists() or not list(le.eligibility_dir(out).glob("*.json"))


def test_a_passing_group_trades_from_the_paper_start(out):
    freeze(out, "l1_momentum", all_pass("l1_momentum"))
    events = decide(out)
    r = rec(out, "l1_momentum")
    assert r["trades"] is True and r["start"] == "2027-01-04"
    assert r["sleeves"] == {"raw": "lab/l1_momentum/raw", "managed": "lab/l1_momentum/managed"}
    assert r["read_sha256"] and r["read_date"] == "2026-12-10"
    assert [e.kind for e in events if e.subject == "l1_momentum"] == ["decided"]


def test_not_decided_before_the_night_before_the_start(out):
    freeze(out, "l1_momentum", all_pass("l1_momentum"))
    decide(out, pinned=date(2026, 12, 30))
    assert not le.group_path(out, "l1_momentum").exists()


@pytest.mark.parametrize("arm", ["raw", "managed"])
def test_any_failing_arm_stops_the_group(out, arm):
    freeze(out, "l1_momentum", all_pass("l1_momentum", **{arm: _gate(False)}))
    decide(out)
    r = rec(out, "l1_momentum")
    assert r["trades"] is False and arm in r["reason"]
    assert "lab/l1_momentum/raw" not in le.trading_sleeves(out)


def test_a_read_naming_another_study_fails(out):
    path = freeze(out, "l1_momentum", all_pass("l1_momentum"))
    data = json.loads(path.read_text())
    data["study"] = "l3_quality"
    path.write_text(json.dumps(data))
    decide(out)
    assert rec(out, "l1_momentum")["trades"] is False


def test_holm_and_guard_b_are_recorded_but_never_decide(out):
    freeze(out, "l1_momentum", all_pass("l1_momentum"), p=0.4)
    guards = {"groups": {"l1_momentum": {"holm": {"passes": False, "p": 0.4, "threshold": 0.00625},
                                         "lottery": {"passes": False, "measurable": True}}}}
    decide(out, guards=guards)
    r = rec(out, "l1_momentum")
    assert r["trades"] is True
    info = r["not_a_trading_condition"]
    assert info["holm_passes"] is False and info["lottery_passes"] is False and info["p_better"] == 0.4


def test_unreadable_read_fails_closed_writes_nothing_and_pushes_once(out):
    path = out / "lab_studies" / "l1_momentum_backtest.json"
    path.parent.mkdir(parents=True)
    path.write_text("{not json")
    first = decide(out)
    second = decide(out)
    assert not le.group_path(out, "l1_momentum").exists()
    kinds = [(e.kind, e.push) for e in first if e.subject == "l1_momentum"]
    assert kinds == [("unreadable", True)]
    assert [(e.kind, e.push) for e in second if e.subject == "l1_momentum"] == [("unreadable", False)]


def test_unknown_read_date_is_not_decided(out):
    freeze(out, "l1_momentum", all_pass("l1_momentum"), log=False)
    events = decide(out)
    assert not le.group_path(out, "l1_momentum").exists()
    assert any(e.kind == "read_date_unknown" for e in events)


def test_the_draft_note_dates_a_read_without_a_log_line(out):
    freeze(out, "l1_momentum", all_pass("l1_momentum"), log=False)
    (out / "lab_studies" / "l1_momentum_note.md").write_text("- 2026-12-12 (backtest read, frozen ...)\n")
    decide(out)
    r = rec(out, "l1_momentum")
    assert r["read_date"] == "2026-12-12" and r["read_date_source"] == "l1_momentum_note.md"


def test_decided_once_never_flips(out):
    path = freeze(out, "l1_momentum", all_pass("l1_momentum"))
    decide(out)
    before = le.group_path(out, "l1_momentum").read_text()
    # Even if the frozen file were changed, the decision stands.
    data = json.loads(path.read_text())
    data["gate"]["raw"] = _gate(False)
    path.write_text(json.dumps(data))
    decide(out, pinned=date(2027, 1, 4), now=NOW + timedelta(days=4))
    assert le.group_path(out, "l1_momentum").read_text() == before


# ---------------------------------------------------------------------------
# Dates-move rule
# ---------------------------------------------------------------------------

def test_group_start_dates_move_rule():
    assert le.group_start(date(2026, 12, 20), PAPER_START, weekdays) == PAPER_START
    # Read after the start: the first session of the month after the read.
    assert le.group_start(date(2027, 1, 15), PAPER_START, weekdays) == date(2027, 2, 1)
    assert le.group_start(date(2027, 4, 2), PAPER_START, weekdays) == date(2027, 5, 3)  # May 1 is a Saturday
    # On the start: moves. lab_README dated note of 2026-11-30 (later, live review fixes, item 6):
    # "by then" means before the start date's first fill cycle; the code reads a freeze date as a
    # whole ET date, the stricter form, so any read frozen on the start date moves (behavior kept).
    assert le.group_start(date(2027, 1, 4), PAPER_START, weekdays) == date(2027, 2, 1)
    assert le.group_start(date(2027, 1, 15), PAPER_START, lambda d: None) is None


def test_a_late_read_starts_the_month_after_it(out):
    freeze(out, "l1_momentum", all_pass("l1_momentum"), frozen_on="2027-01-20T08:00:00+00:00")
    decide(out, pinned=date(2027, 1, 21), now=datetime(2027, 1, 22, 7, tzinfo=timezone.utc))
    assert not le.group_path(out, "l1_momentum").exists()  # decided on the night of Jan 29
    decide(out, pinned=date(2027, 1, 29), now=datetime(2027, 1, 30, 7, tzinfo=timezone.utc))
    assert rec(out, "l1_momentum")["start"] == "2027-02-01"


def test_read_date_is_the_et_date_of_the_freeze():
    # 03:00 UTC on Dec 11 is still Dec 10 in New York.
    assert le._et_date("2026-12-11T03:00:00+00:00") == date(2026, 12, 10)


# ---------------------------------------------------------------------------
# Shared controls
# ---------------------------------------------------------------------------

def test_equal_weight_is_the_and_of_every_gating_read_and_stops_its_groups(out):
    freeze(out, "l5_short_term_reversal", all_pass("l5_short_term_reversal"))
    freeze(out, "l6_low_volatility", all_pass("l6_low_volatility", equal_weight=_gate(False)))
    decide(out)
    ew = json.loads((le.eligibility_dir(out) / le.EQUAL_WEIGHT_FILE).read_text())
    assert ew["gate_passes"] is False and {r["read"] for r in ew["reads"]} == {
        "l5_short_term_reversal", "l6_low_volatility"}
    assert rec(out, "l5_short_term_reversal")["trades"] is False
    assert rec(out, "l6_low_volatility")["trades"] is False
    assert EQUAL_WEIGHT_SLEEVE_ID not in le.trading_sleeves(out)


def test_equal_weight_trades_with_its_groups(out):
    freeze(out, "l5_short_term_reversal", all_pass("l5_short_term_reversal"))
    freeze(out, "l6_low_volatility", all_pass("l6_low_volatility", low_vol=_gate(False)))
    decide(out)
    trading = le.trading_sleeves(out)
    assert set(trading) >= {"lab/l5_short_term_reversal/losers", EQUAL_WEIGHT_SLEEVE_ID}
    assert "lab/l6_low_volatility/low_vol" not in trading
    assert trading[EQUAL_WEIGHT_SLEEVE_ID].start == PAPER_START


def test_a_later_disagreeing_read_is_logged_never_flipped(out):
    freeze(out, "l5_short_term_reversal", all_pass("l5_short_term_reversal"))
    decide(out)
    before = (le.eligibility_dir(out) / le.EQUAL_WEIGHT_FILE).read_text()
    freeze(out, "l8_value", {"equal_weight": _gate(False), "cheap": _gate()},
           frozen_on="2027-02-10T08:00:00+00:00")
    events = decide(out, pinned=date(2027, 2, 10), now=datetime(2027, 2, 11, 7, tzinfo=timezone.utc))
    assert (le.eligibility_dir(out) / le.EQUAL_WEIGHT_FILE).read_text() == before
    assert [e.kind for e in events if e.kind == "disagreement"] == ["disagreement"]
    log = (le.eligibility_dir(out) / le.DISAGREEMENTS_FILE).read_text().splitlines()
    assert len(log) == 1
    again = decide(out, pinned=date(2027, 2, 11), now=datetime(2027, 2, 12, 7, tzinfo=timezone.utc))
    assert not [e for e in again if e.kind == "disagreement"]  # logged once


def test_random_control_uses_only_the_monthly_reads(out):
    # L3's read gates a QUARTERLY random book as failing (all_pass sets it so);
    # it must not count. L1's monthly one passes.
    freeze(out, "l1_momentum", all_pass("l1_momentum"))
    freeze(out, "l3_quality", all_pass("l3_quality"))
    decide(out)
    rnd = json.loads((le.eligibility_dir(out) / le.RANDOM_FILE).read_text())
    assert rnd["gate_passes"] is True and [r["read"] for r in rnd["reads"]] == ["l1_momentum"]
    assert RANDOM_CONTROL_SLEEVE_ID in le.trading_sleeves(out)


def test_random_control_needs_a_trading_stock_group(out):
    freeze(out, "l1_momentum", all_pass("l1_momentum", managed=_gate(False)))
    decide(out)
    rnd = json.loads((le.eligibility_dir(out) / le.RANDOM_FILE).read_text())
    assert rnd["gate_passes"] is True
    assert le.trading_sleeves(out) == {}


def test_random_control_failing_stops_no_group(out):
    freeze(out, "l1_momentum", all_pass("l1_momentum", control=_gate(False)))
    decide(out)
    trading = le.trading_sleeves(out)
    assert "lab/l1_momentum/managed" in trading and RANDOM_CONTROL_SLEEVE_ID not in trading


def test_an_unreadable_gating_read_holds_the_shared_control_and_its_group(out):
    freeze(out, "l5_short_term_reversal", all_pass("l5_short_term_reversal"))
    bad = out / "lab_studies" / "l6_low_volatility_backtest.json"
    bad.write_text("[]")
    decide(out)
    assert not (le.eligibility_dir(out) / le.EQUAL_WEIGHT_FILE).exists()
    assert not le.group_path(out, "l5_short_term_reversal").exists()


def test_missing_paper_start_decides_nothing(out):
    freeze(out, "l1_momentum", all_pass("l1_momentum"))
    events = le.decide_all(out, pinned_end=PINNED, now_utc=NOW, paper_start=None, is_trading_day=weekdays)
    assert [e.kind for e in events] == ["error"] and not le.group_path(out, "l1_momentum").exists()


def test_groups_without_a_live_builder_are_never_decided(out):
    # L9 and L10 are backtest only (no live builder, no paper arm); a stray read for them is
    # never decided. (L2 and L4 have live builders now.)
    assert "l2_ml_ranker" in le.LIVE_GROUPS and "l4_etf_trend" in le.LIVE_GROUPS
    for group in ("l9_random_lottery", "l10_insider"):
        assert group not in le.LIVE_GROUPS
        freeze(out, group, {"treatment": _gate(), "control": _gate()})
    decide(out)
    assert not le.group_path(out, "l9_random_lottery").exists() and not le.group_path(out, "l10_insider").exists()


def test_l7_trades_when_both_its_arms_pass_and_never_on_one(out):
    # Lab plan PR 4: L7 is decided on its own two arms (its primary control is
    # all_reporters, an arm of its own).
    freeze(out, "l7_earnings_drift", all_pass("l7_earnings_drift"))
    decide(out)
    r = rec(out, "l7_earnings_drift")
    assert r["trades"] is True and r["start"] == "2027-01-04"
    assert r["sleeves"] == {"all_reporters": "lab/l7_earnings_drift/all_reporters",
                            "top_surprise": "lab/l7_earnings_drift/top_surprise"}
    out2 = out.parent / "out2"
    freeze(out2, "l7_earnings_drift", all_pass("l7_earnings_drift", all_reporters=_gate(False)))
    decide(out2)
    r2 = rec(out2, "l7_earnings_drift")
    assert r2["trades"] is False and "all_reporters" in r2["reason"]


def test_l8_needs_cheap_and_the_shared_equal_weight_arm(out):
    freeze(out, "l8_value", all_pass("l8_value", equal_weight=_gate(False)))
    decide(out)
    r = rec(out, "l8_value")
    assert r["trades"] is False and "lab/control/equal_weight" in r["reason"]
    ew = json.loads((le.eligibility_dir(out) / le.EQUAL_WEIGHT_FILE).read_text())
    assert ew["gate_passes"] is False and [u["read"] for u in ew["reads"]] == ["l8_value"]
    out2 = out.parent / "out2"
    freeze(out2, "l8_value", all_pass("l8_value"))
    decide(out2)
    assert rec(out2, "l8_value")["trades"] is True
    assert le.trading_sleeves(out2)["lab/l8_value/cheap"].start == PAPER_START


def test_l7_starts_at_the_first_fill_after_its_read_freezes_and_its_reads_move_with_it(out):
    # Operator decision 3, 2026-11-30: not the first session of the next month.
    freeze(out, "l7_earnings_drift", all_pass("l7_earnings_drift"), frozen_on="2027-01-12T08:00:00+00:00")
    decide(out, pinned=date(2027, 1, 11), now=datetime(2027, 1, 12, 8, tzinfo=timezone.utc))
    assert not le.group_path(out, "l7_earnings_drift").exists()      # decided the night before the start
    decide(out, pinned=date(2027, 1, 12), now=datetime(2027, 1, 13, 7, 30, tzinfo=timezone.utc))
    r = rec(out, "l7_earnings_drift")
    assert r["trades"] is True and r["start"] == "2027-01-13"
    assert "decision 3" in r["start_rule"]
    # The registered reads (2027-04-01, 2028-01-03 for a 2027-01-04 start) move by 9 days.
    assert (r["fidelity_read"], r["edge_read"]) == ("2027-04-10", "2028-01-12")
    assert le.trading_sleeves(out)["lab/l7_earnings_drift/top_surprise"].start == date(2027, 1, 13)


def test_l8_starts_at_its_first_quarterly_fill_after_its_read_freezes(out):
    freeze(out, "l8_value", all_pass("l8_value"), frozen_on="2027-01-12T08:00:00+00:00")
    decide(out, pinned=date(2027, 1, 12), now=datetime(2027, 1, 13, 7, 30, tzinfo=timezone.utc))
    assert not le.group_path(out, "l8_value").exists()
    decide(out, pinned=date(2027, 3, 31), now=datetime(2027, 4, 1, 6, 30, tzinfo=timezone.utc))
    r = rec(out, "l8_value")
    assert r["trades"] is True and r["start"] == "2027-04-01"         # the fill after the March quarter end
    assert (r["fidelity_read"], r["edge_read"]) == ("2027-06-27", "2028-03-30")


def test_first_fill_after_never_precedes_the_paper_start_and_fails_closed():
    assert le.first_fill_after(date(2026, 12, 10), PAPER_START, "event", weekdays) == PAPER_START
    assert le.first_fill_after(date(2026, 12, 10), PAPER_START, "quarterly", weekdays) == PAPER_START
    assert le.first_fill_after(date(2027, 1, 15), PAPER_START, "event", weekdays) == date(2027, 1, 18)
    assert le.first_fill_after(date(2027, 1, 15), PAPER_START, "event", lambda d: None) is None


def test_decided_groups_lists_each_decided_groups_start_and_reads(out):
    freeze(out, "l7_earnings_drift", all_pass("l7_earnings_drift"), frozen_on="2027-01-12T08:00:00+00:00")
    decide(out, pinned=date(2027, 1, 12), now=datetime(2027, 1, 13, 7, 30, tzinfo=timezone.utc))
    got = le.decided_groups(out)
    assert got == {"l7_earnings_drift": {"trades": True, "start": "2027-01-13", "fidelity_read": "2027-04-10",
                                         "edge_read": "2028-01-12",
                                         "reason": "every arm and its primary control pass the gate"}}


def test_the_module_never_imports_scripts():
    import ast

    tree = ast.parse(Path(le.__file__).read_text())
    mods = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    mods |= {a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    assert not any(m == "scripts" or m.startswith("scripts.") for m in mods)
