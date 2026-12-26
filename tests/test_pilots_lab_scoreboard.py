"""tests/test_pilots_lab_scoreboard.py -- pilots/lab_scoreboard.py (``GET /strategy/lab-scoreboard``).

The scoreboard re-composes the Experiments hub, the rule-study cards and the lab registry, so
the tests build the hub payload with the real ``pilots.experiments.build_experiments`` (fixtures
shared with ``tests/test_pilots_experiments.py``) and feed it to the pure
:func:`pilots.lab_scoreboard.build_scoreboard`. They pin: the six sections, per-row
fields, each degraded source, and the no-peek rules (counts and status only for rule-study and
lab rows; a module sleeve's P&L only after M1's read is frozen; a verdict only from a frozen read).
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from execution import lab_registry as lr
from pilots import experiments as ex
from pilots import lab_backtest_results as lbr
from pilots import lab_scoreboard as sb
from tests.test_pilots_experiments import (
    NOW, _lab, _m1_collecting, _payloads, _promotions, _rule_studies, _s2_card, _s3_card, _strategy,
)

MODULE_TARGETS = {"sleeves": {"module/value": None, "module/quality": "no scored universe this cycle",
                              "module/momentum": "market closed", "module/control_random": None},
                  "session_date": "2026-11-26", "note": None}


def _hub(now=NOW, **over):
    base = dict(lab_registry={"sleeves": lr.planned_sleeve_dicts()}, module_sleeve_targets=MODULE_TARGETS)
    base.update(over)
    payloads = _payloads(**base)
    return ex.build_experiments(payloads, {k: None for k in payloads}, now)


def _board(hub=None, *, rs=None, targets=MODULE_TARGETS, ex_err=None, rs_err=None, targets_err=None, **hub_over):
    payloads = {"experiments": hub if hub is not None else _hub(**hub_over),
                "rule_studies": rs if rs is not None else _rule_studies(),
                "module_targets": targets,
                "lab_backtests": lbr.load_backtests("/nonexistent", [s.group for s in lr.LAB_STUDIES]),
                "forecast_studies": lbr.load_forecast_studies("/nonexistent")}
    errors = {"experiments": ex_err, "rule_studies": rs_err, "module_targets": targets_err}
    return sb.build_scoreboard(payloads, errors, NOW, switch_reader=lambda name: True)


def _sec(board, kind):
    return next(s for s in board["sections"] if s["kind"] == kind)


def _row(board, kind, rid):
    return next(r for r in _sec(board, kind)["rows"] if r["id"] == rid)


# ---------------------------------------------------------------------------
# shape
# ---------------------------------------------------------------------------
def test_six_sections_in_fixed_order_and_json_safe():
    b = _board()
    assert [s["kind"] for s in b["sections"]] == ["main_pipeline", "forward_test", "module_sleeve",
                                                  "rule_study", "lab", "standalone_study"]
    json.dumps(b, allow_nan=False)
    assert b["error"] is None and b["no_peek_note"]
    assert all(s["available"] for s in b["sections"])
    row_keys = set(sb._blank_row("x", "lab", "x"))
    for s in b["sections"]:
        for r in s["rows"]:
            assert set(r) == row_keys, (s["kind"], r["id"])
            assert r["status"] in sb.STATUSES


def test_main_row_uses_the_freeze_count_and_target():
    r = _row(_board(), "main_pipeline", "main_pipeline")
    assert (r["n_closed"], r["status"]) == (38, "collecting")
    assert r["sample"] == {"n": 38, "planned_n": 50, "unit": "trades",
                           "basis": "paper track-record target (the freeze count)"}
    assert r["realized_pnl"] == pytest.approx(212.4)
    assert r["control"]["id"] is None and "live strategy" in r["control"]["reason"]
    assert r["readable_on"]["kind"] == "kelly_sample" and r["readable_on"]["date"] is None
    assert "no projected date" in r["readable_on"]["reason"]


def test_main_readable_on_uses_the_kelly_projected_date_only_when_projected():
    rd = _payloads()["readiness"]
    rd["freeze"]["kelly_pace"] = {"status": "projected", "projected_date": "2027-01-15", "reason": None}
    hub = _hub(readiness=rd)
    r = _row(_board(hub), "main_pipeline", "main_pipeline")
    assert r["readable_on"]["date"] == "2027-01-15" and r["readable_on"]["kind"] == "kelly_sample"


def test_forward_rows_have_counts_control_and_no_invented_read_date():
    b = _board()
    rows = _sec(b, "forward_test")["rows"]
    assert {r["id"] for r in rows} == {"macd-trend/MACD_LongOnly", "dip-buyer/RSI2_Gated"}
    r = _row(b, "forward_test", "macd-trend/MACD_LongOnly")
    assert r["n_closed"] == 3 and r["control"]["label"] == "its own backtest"
    assert r["readable_on"]["date"] is None and r["readable_on"]["reason"]
    assert r["tests"] and r["sample"]["planned_n"] == 10


# ---------------------------------------------------------------------------
# module sleeves + M1 no-peek
# ---------------------------------------------------------------------------
def test_module_skip_reasons_and_status():
    po = _payloads()["paper_outcomes"]
    b = _board(hub=_hub())
    # module/quality is planned, has no ledger row and was skipped: "skipped" with the reason.
    q = _row(b, "module_sleeve", "module/quality")
    assert q["status"] == "skipped" and q["skip_reason"] == "no scored universe this cycle"
    assert "no scored universe" in q["status_reason"] and (q["n_closed"], q["n_open"]) == (0, 0)
    # a sleeve that has traded keeps collecting; the skip reason is still shown
    m = _row(b, "module_sleeve", "module/momentum")
    assert m["status"] != "skipped" and m["skip_reason"] == "market closed"  # it has traded
    # a sleeve with no skip reason has none
    assert _row(b, "module_sleeve", "module/value")["skip_reason"] is None
    assert po  # fixture sanity


def test_module_rows_carry_the_control_and_the_m1_plan():
    b = _board(hub=_hub(m1=_m1_collecting(planned_n=120, floor_n=60, hard_stop="2027-11-26")))
    m = _row(b, "module_sleeve", "module/momentum")
    assert m["control"]["id"] == "module/control_random"
    ctl = _row(b, "module_sleeve", "module/control_random")
    assert ctl["is_control"] and ctl["status"] == "control" and "control" in ctl["control"]["label"]
    assert m["sample"]["planned_n"] == 120 and m["sample"]["n"] == 7  # M1 qualifying trips
    assert m["readable_on"]["latest"] == "2027-11-26"
    assert _sec(b, "module_sleeve")["study"]["hard_stop"] == "2027-11-26"


def test_module_pnl_is_withheld_until_m1_is_frozen():
    b = _board()
    for r in _sec(b, "module_sleeve")["rows"]:
        assert r["realized_pnl"] is None and "M1" in r["realized_pnl_reason"], r["id"]
        assert r["verdict"] is None
    # counts are still shown
    assert _row(b, "module_sleeve", "module/momentum")["n_closed"] == 31


def test_module_pnl_and_verdict_shown_after_m1_freeze():
    m1 = _m1_collecting(read_state="frozen", read={"read_day": "2026-12-01"},
                        verdicts=[{"module": "momentum", "strategy_id": "module/momentum", "verdict": "PASS",
                                   "verdict_reason": "ok", "n": 31}])
    b = _board(hub=_hub(m1=m1))
    r = _row(b, "module_sleeve", "module/momentum")
    assert r["realized_pnl"] is not None and r["status"] == "decided" and r["verdict"] == "PASS"
    assert r["readable_on"]["kind"] == "frozen" and r["readable_on"]["date"] == "2026-12-01"


def test_module_targets_unreadable_is_disclosed_not_guessed():
    b = _board(targets=None, targets_err="OSError: boom")
    sec = _sec(b, "module_sleeve")
    assert "skip reasons unavailable" in sec["reason"]
    assert all(r["skip_reason"] is None for r in sec["rows"])
    assert any("unreadable" in (r["skip_note"] or "") for r in sec["rows"])


# ---------------------------------------------------------------------------
# rule studies + no-peek
# ---------------------------------------------------------------------------
def test_rule_study_rows_counts_control_and_readable_date():
    b = _board()
    s2 = _row(b, "rule_study", "s2_atr_stop")
    assert s2["status"] == "collecting" and (s2["n_closed"], s2["n_open"], s2["n_unit"]) == (6, 4, "legs")
    assert s2["control"]["id"] == "s2_atr_stop/A"
    assert [(a["arm"], a["role"]) for a in s2["arms"]] == [("A", "control"), ("B", "treatment"), ("C", "treatment")]
    assert s2["doc_path"] == "docs/experiments/s2_atr_stop.md"
    s3 = _row(b, "rule_study", "s3_entry_rules")
    assert s3["status"] == "paused" and s3["status_reason"] == "control setting drifted"


def test_rule_study_queue_rows_not_started():
    rs = _rule_studies()
    rs["queue"] = [{"study_id": "s4_extended_hours_entries", "title": "S4: defer", "doc_path": "d.md",
                    "state": "queued", "reason": "collection_not_built", "reasons": ["collection_not_built"]},
                   {"study_id": "s2_atr_stop", "title": "dup", "state": "active", "reasons": []}]
    rs["slots"] = {"max": 5, "held": 2, "holders": [], "over_cap": False}
    b = _board(rs=rs)
    q = _row(b, "rule_study", "s4_extended_hours_entries")
    assert q["status"] == "not_started" and "collection_not_built" in q["status_reason"]
    assert q["realized_pnl"] is None and q["readable_on"]["date"] is None
    assert [r["id"] for r in _sec(b, "rule_study")["rows"]].count("s2_atr_stop") == 1  # no duplicate
    assert _sec(b, "rule_study")["slots"] == {"max": 5, "held": 2}


def test_rule_studies_and_labs_never_show_pnl_or_a_verdict_before_the_frozen_read():
    # Hub rows for rule arms carry metrics once frozen; the scoreboard must not repeat them,
    # and an UNFROZEN study must show no verdict even if its payload carried results.
    leaky = _s2_card("collecting", frozen_read={"results": {"A": {"verdict": "WIN", "verdict_reason": "peek"}}})
    b = _board(rs=_rule_studies(leaky, _s3_card()))
    for sec in ("rule_study", "lab"):
        for r in _sec(b, sec)["rows"]:
            assert r["realized_pnl"] is None and r["realized_pnl_reason"], (sec, r["id"])
            assert r["verdict"] is None
            for a in r["arms"]:
                assert a.get("verdict") is None, (r["id"], a)


def test_frozen_study_shows_verdicts_from_the_frozen_read_only_and_still_no_pnl():
    frozen = {"today_et": "2026-12-20",
              "results": {"A": {"verdict": "CONTROL", "verdict_reason": "control"},
                          "B": {"verdict": "KEEP_A", "verdict_reason": "no edge"},
                          "C": {"verdict": "KEEP_A", "verdict_reason": "no edge"}}}
    b = _board(rs=_rule_studies(_s2_card("frozen", frozen_read=frozen), _s3_card()))
    s2 = _row(b, "rule_study", "s2_atr_stop")
    assert s2["status"] == "decided"
    assert {a["arm"]: a["verdict"] for a in s2["arms"]} == {"A": "CONTROL", "B": "KEEP_A", "C": "KEEP_A"}
    assert s2["realized_pnl"] is None and "frozen read" in s2["realized_pnl_reason"]
    assert s2["readable_on"]["kind"] == "frozen" and s2["readable_on"]["date"] == "2026-12-20"


def test_adopted_arm_marks_the_study_adopted():
    promo = {"id": 7, "study_id": "s2_atr_stop", "arm": "B", "status": "applied", "key": "K",
             "value_before": 2.5, "value_after": 2.0, "reason": "r"}
    frozen = {"today_et": "2026-12-20", "results": {a: {"verdict": "x"} for a in "ABC"}}
    b = _board(rs=_rule_studies(_s2_card("frozen", frozen_read=frozen), _s3_card()),
               promotions=_promotions([promo]))
    assert _row(b, "rule_study", "s2_atr_stop")["status"] == "adopted"


def test_data_unavailable_study_has_unknown_counts_not_zero():
    card = _s2_card("data_unavailable")
    card["read_state_detail"] = "shadow legs unreadable"
    card["progress"] = None
    b = _board(rs=_rule_studies(card, _s3_card()), hub=_hub(rule_studies=_rule_studies(card, _s3_card())))
    s2 = _row(b, "rule_study", "s2_atr_stop")
    assert s2["status"] == "unavailable" and s2["n_closed"] is None and s2["counts_reason"]


# ---------------------------------------------------------------------------
# labs
# ---------------------------------------------------------------------------
def test_lab_rows_cover_every_registered_study_and_shared_control():
    b = _board()
    rows = _sec(b, "lab")["rows"]
    ids = {r["id"] for r in rows}
    assert {f"L{i}" for i in range(1, 10)} <= ids
    assert {c.sleeve_id for c in lr.SHARED_CONTROLS} <= ids
    l9 = _row(b, "lab", "L9")
    assert l9["status"] == "backtest_only" and l9["control"]["id"] is None and l9["arms"] == []
    l4 = _row(b, "lab", "L4")
    # L4 is registered (operator OK 2026-11-30): its paper condition and the
    # registered reads, which hold while its read freezes in December 2026.
    assert l4["status"] == "not_started" and l4["status_reason"] == "L4: paper from 2027-01-04 if both arms pass the gate"
    assert [r["date"] for r in l4["reads"]] == ["2027-04-01", "2028-01-03"]
    l1 = _row(b, "lab", "L1")
    assert l1["control"]["id"] == "lab/l1_momentum/raw"
    assert [a["sleeve_id"] for a in l1["arms"]] == ["lab/l1_momentum/raw", "lab/l1_momentum/managed"]
    assert l1["planned"] and (l1["n_closed"], l1["n_open"]) == (0, 0)
    ctrl = _row(b, "lab", "lab/control/equal_weight")
    assert ctrl["is_control"] and "L5" in ctrl["control"]["reason"]


def test_lab_readable_on_is_the_registered_read_date_and_moves_to_edge_after_fidelity():
    l1 = _row(_board(), "lab", "L1")
    assert l1["readable_on"]["date"] == lr.LAB_STUDIES[0].fidelity_read
    assert l1["readable_on"]["latest"] == lr.LAB_STUDIES[0].edge_read
    assert [r["kind"] for r in l1["reads"]] == ["fidelity read", "edge read"]
    assert "planned" in l1["readable_on"]["reason"]
    later = sb.build_scoreboard({"experiments": _hub(), "rule_studies": _rule_studies(),
                                 "module_targets": MODULE_TARGETS}, {},
                                datetime(2027, 6, 1, tzinfo=timezone.utc), switch_reader=lambda n: True)
    assert _row(later, "lab", "L1")["readable_on"]["kind"] == "edge read"


def test_l7_and_l8_read_dates_come_from_their_actual_start_never_the_registered_ones():
    # Operator decision 3, 2026-11-30: they start at the first fill after their
    # read freezes and passes; their reads move with that start.
    none_yet = sb.build_scoreboard({"experiments": _hub(), "rule_studies": _rule_studies(),
                                    "module_targets": MODULE_TARGETS, "lab_decided": {}}, {}, NOW,
                                   switch_reader=lambda n: True)
    for sid in ("L7", "L8"):
        r = _row(none_yet, "lab", sid)
        assert r["reads"] == [] and r["readable_on"]["date"] is None
        assert "not decided yet" in r["readable_on"]["reason"] and "first fill" in r["readable_on"]["reason"]
    decided = {"l7_earnings_drift": {"trades": True, "start": "2026-12-03", "fidelity_read": "2027-02-28",
                                     "edge_read": "2027-12-02", "reason": "ok"},
               "l8_value": {"trades": False, "start": "2027-01-04", "reason": "cheap: gate not passed"}}
    b = sb.build_scoreboard({"experiments": _hub(), "rule_studies": _rule_studies(),
                             "module_targets": MODULE_TARGETS, "lab_decided": decided}, {}, NOW,
                            switch_reader=lambda n: True)
    l7 = _row(b, "lab", "L7")
    assert l7["readable_on"]["date"] == "2027-02-28" and l7["readable_on"]["latest"] == "2027-12-02"
    assert l7["readable_on"]["reason"].startswith("set from the actual start")
    l8 = _row(b, "lab", "L8")
    assert l8["readable_on"]["date"] is None and "does not paper trade" in l8["readable_on"]["reason"]
    unknown = sb.build_scoreboard({"experiments": _hub(), "rule_studies": _rule_studies(),
                                   "module_targets": MODULE_TARGETS, "lab_decided": None},
                                  {"lab_decided": "boom"}, NOW, switch_reader=lambda n: True)
    assert "boom" in _row(unknown, "lab", "L7")["readable_on"]["reason"]
    # L1 keeps its registered dates.
    assert _row(b, "lab", "L1")["readable_on"]["date"] == lr.LAB_STUDIES[0].fidelity_read


def test_br020_a_registered_group_shows_its_records_moved_reads_once_decided():
    # Batch review 16 br020: a group with registered dates (no start_rule) whose read froze
    # after the lab start has its reads moved in its eligibility record (dates-move rule).
    # The scoreboard showed the registered dates; it must show the record's.
    l4 = next(s for s in lr.LAB_STUDIES if s.study_id == "L4")
    assert not getattr(l4, "start_rule", None) and l4.fidelity_read
    decided = {
        "l4_etf_trend": {"trades": True, "start": "2027-02-01", "fidelity_read": "2027-05-03",
                         "edge_read": "2028-02-01", "reason": "ok"},
        "l1_momentum": {"trades": True, "start": "2026-12-01", "fidelity_read": None,
                        "edge_read": None, "reason": "ok"},
        "l6_low_volatility": {"trades": False, "start": "2026-12-01", "reason": "low_vol: gate not passed"},
    }
    b = sb.build_scoreboard({"experiments": _hub(), "rule_studies": _rule_studies(),
                             "module_targets": MODULE_TARGETS, "lab_decided": decided}, {}, NOW,
                            switch_reader=lambda n: True)
    r4 = _row(b, "lab", "L4")
    assert r4["reads"] == [{"kind": "fidelity read", "date": "2027-05-03"},
                           {"kind": "edge read", "date": "2028-02-01"}]
    assert (r4["readable_on"]["date"], r4["readable_on"]["latest"]) == ("2027-05-03", "2028-02-01")
    assert r4["readable_on"]["reason"].startswith("set from the actual start")
    # Decided before the lab start (no moved reads in the record): the registered dates stay.
    r1 = _row(b, "lab", "L1")
    assert r1["readable_on"]["date"] == lr.LAB_STUDIES[0].fidelity_read
    assert r1["readable_on"]["reason"].startswith("planned")
    # Decided not to paper trade: no paper read date at all, and the gate reason says why.
    r6 = _row(b, "lab", "L6")
    assert r6["reads"] == [] and r6["readable_on"]["date"] is None
    assert "does not paper trade" in r6["readable_on"]["reason"]
    # Eligibility unreadable: a registered group keeps its registered dates (unchanged).
    unknown = sb.build_scoreboard({"experiments": _hub(), "rule_studies": _rule_studies(),
                                   "module_targets": MODULE_TARGETS, "lab_decided": None},
                                  {"lab_decided": "boom"}, NOW, switch_reader=lambda n: True)
    assert _row(unknown, "lab", "L4")["readable_on"]["date"] == l4.fidelity_read


def test_lab_counts_are_summed_but_outcomes_stay_hidden():
    lab = _lab(stats={"lab/l1_momentum/raw": {"n": 4, "wins": 3, "total_pnl": 999.0},
                      "lab/l1_momentum/managed": {"n": 2}},
               opened={"lab/l1_momentum/raw": 1, "lab/l1_momentum/managed": 2}, started=True)
    b = _board(hub=_hub(lab=lab))
    l1 = _row(b, "lab", "L1")
    assert (l1["n_closed"], l1["n_open"], l1["status"]) == (6, 3, "collecting")
    assert l1["realized_pnl"] is None and "999" not in json.dumps(l1)


# ---------------------------------------------------------------------------
# degraded sources
# ---------------------------------------------------------------------------
def test_experiments_source_down_degrades_hub_sections_but_not_rule_studies():
    b = sb.build_scoreboard(
        {"experiments": None, "rule_studies": _rule_studies(), "module_targets": MODULE_TARGETS},
        {"experiments": "RuntimeError: db locked", "rule_studies": None, "module_targets": None}, NOW,
        switch_reader=lambda n: True)
    for kind in ("forward_test", "module_sleeve"):
        s = _sec(b, kind)
        assert s["available"] is False and "db locked" in s["reason"] and s["rows"] == []
    main = _row(b, "main_pipeline", "main_pipeline")
    assert main["status"] == "unavailable" and main["n_closed"] is None
    rules = _sec(b, "rule_study")
    assert rules["available"] and rules["rows"] and "need the Experiments sources" in rules["reason"]
    assert all(r["n_closed"] is None for r in rules["rows"])  # unknown, never 0
    lab = _sec(b, "lab")
    backtest_only = {st.study_id for st in lr.LAB_STUDIES if st.status == lr.STATUS_BACKTEST_ONLY}
    assert all(r["status"] == "unavailable" for r in lab["rows"] if r["id"] not in backtest_only)
    assert all(r["n_closed"] is None for r in lab["rows"])
    assert b["sources"]["experiments"]["ok"] is False
    json.dumps(b, allow_nan=False)


def test_rule_studies_down_degrades_only_that_section():
    b = sb.build_scoreboard({"experiments": _hub(), "rule_studies": None, "module_targets": MODULE_TARGETS},
                            {"rule_studies": "ImportError: x"}, NOW, switch_reader=lambda n: True)
    s = _sec(b, "rule_study")
    assert s["available"] is False and "ImportError" in s["reason"] and s["rows"] == []
    assert _sec(b, "lab")["rows"] and _sec(b, "forward_test")["rows"]


def test_a_failing_section_builder_never_blanks_the_others(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("kaboom")

    monkeypatch.setattr(sb, "_forward_section", boom)
    b = _board()
    f = _sec(b, "forward_test")
    assert f["available"] is False and "kaboom" in f["reason"]
    assert _sec(b, "lab")["rows"] and _sec(b, "main_pipeline")["rows"]


def test_hub_with_error_and_no_rows_is_treated_as_unavailable():
    b = sb.build_scoreboard({"experiments": ex._empty("experiments unavailable: x", NOW),
                             "rule_studies": _rule_studies(), "module_targets": None}, {}, NOW,
                            switch_reader=lambda n: True)
    assert _sec(b, "main_pipeline")["available"] is False
    assert "unavailable" in _sec(b, "forward_test")["reason"]


def test_switches_are_read_only_booleans_or_null():
    values = {"FORWARD_TEST_ENABLED": True, "MODULE_SLEEVES_ENABLED": False, "RULE_STUDIES_ENABLED": "weird"}
    b = sb.build_scoreboard({"experiments": _hub(), "rule_studies": _rule_studies(),
                             "module_targets": MODULE_TARGETS}, {}, NOW, switch_reader=values.get)
    assert _sec(b, "forward_test")["switches"] == [{"setting": "FORWARD_TEST_ENABLED",
                                                    "label": "Forward-test sleeves", "enabled": True}]
    assert _sec(b, "module_sleeve")["switches"][0]["enabled"] is False
    assert [s["enabled"] for s in _sec(b, "rule_study")["switches"]] == [None, None]  # "weird"/missing: unknown
    assert _sec(b, "main_pipeline")["switches"] == []


def test_summary_counts_exclude_controls():
    b = _board()
    total = sum(1 for s in b["sections"] for r in s["rows"] if not r["is_control"])
    assert b["summary"]["tests"] == total
    assert sum(b["summary"]["by_status"].values()) == total
    assert "control" not in b["summary"]["by_status"]


# ---------------------------------------------------------------------------
# O1 (options shadow book) and A1 (agent paper test)
# ---------------------------------------------------------------------------
def _o1(**over):
    st = {"start_date": "2027-01-04", "snapshots": 3, "first_session": "2026-12-23", "last_session": "2026-12-28",
          "missing_sessions": [], "arms": {a: {"open": 0, "exited": 0, "closed": 0} for a in ("put", "spread")},
          "unfinished_trades": [], "needs_operator": [], "missed": []}
    st.update(over)
    return st


def _a1(**over):
    st = {"start": "2027-01-04", "enabled": True, "started": True, "sessions": [], "missed_decisions": [],
          "missed_marks": [], "decisions_not_used": [], "marked_sessions": 0, "null_marks": [],
          "health_check_at": 63, "verdict_at": 252, "activity": None, "last_run": None, "calendar_unknown": 0}
    st.update(over)
    return st


def _studies(now, o1=None, a1=None, *, errors=None, enabled=True):
    b = sb.build_scoreboard({"options_shadow": o1, "agent_paper": a1}, errors or {}, now,
                            switch_reader=lambda name: enabled)
    json.dumps(b, allow_nan=False)
    return _row(b, "standalone_study", "O1"), _row(b, "standalone_study", "A1"), b


def _facts(row):
    return {f["label"]: (f["value"], f["reason"]) for f in row["facts"]}


def _utc(*a):
    return datetime(*a, 18, 0, tzinfo=timezone.utc)


def test_o1_and_a1_before_their_start():
    o1, a1, b = _studies(_utc(2026, 12, 28), _o1(), _a1(started=False))
    assert o1["status"] == a1["status"] == "not_started"
    assert "2027-01-04" in o1["status_reason"] and "already being recorded" in o1["status_reason"]
    assert _facts(o1)["Days recorded"] == (3, "2026-12-23 to 2026-12-28")
    assert (o1["n_closed"], o1["n_open"]) == (0, 0)
    assert o1["readable_on"]["date"] is None and o1["readable_on"]["latest"] == "2029-01-31"
    # 63 and 252 usable days from 2027-01-04; the read is the next trading day.
    assert a1["readable_on"]["date"] == "2028-01-04" and "projected" in a1["readable_on"]["reason"]
    assert a1["reads"] == [{"kind": "health check", "date": "2027-04-06"}, {"kind": "verdict", "date": "2028-01-04"}]
    assert a1["n_closed"] is None and a1["counts_reason"] == "no trades before the start"
    assert b["sources"]["options_shadow"] == b["sources"]["agent_paper"] == {"ok": True, "reason": None}


def test_o1_counts_misses_and_a_trade_that_needs_a_decision():
    o1, _a, _b = _studies(_utc(2027, 3, 1), _o1(
        arms={"put": {"open": 1, "exited": 1, "closed": 2}, "spread": {"open": 0, "exited": 1, "closed": 3}},
        missing_sessions=[f"2027-02-{d:02d}" for d in (1, 2, 3, 4, 5, 8)],
        missed=[{"session": "2027-02-01", "arm": "put", "phase": "entry", "reason": "no_snapshot"},
                {"session": "2027-02-01", "arm": "spread", "phase": "entry", "reason": "no_snapshot"}],
        needs_operator=[{"arm": "put"}]), _a1())
    assert o1["status"] == "collecting" and "1 trade expired" in o1["status_reason"]
    assert "needs an operator decision" in o1["status_reason"]
    assert (o1["n_closed"], o1["n_open"], o1["sample"]["n"], o1["sample"]["planned_n"]) == (5, 1, 2, 24)
    f = _facts(o1)
    assert f["Days missed"] == (6, "latest: 2027-02-02, 2027-02-03, 2027-02-04, 2027-02-05, 2027-02-08")
    assert f["Decisions missed"] == (2, "2027-02-01") and f["Exited, result pending"] == (2, None)


@pytest.mark.parametrize("now,puts,status", [
    (_utc(2028, 6, 1), 23, "collecting"), (_utc(2028, 6, 1), 24, "ready"),
    (_utc(2029, 1, 30), 3, "collecting"), (_utc(2029, 1, 31), 3, "ready"),
])
def test_o1_is_ready_at_24_closed_puts_or_the_latest_date(now, puts, status):
    arms = {"put": {"open": 0, "exited": 0, "closed": puts}, "spread": {"open": 0, "exited": 0, "closed": 40}}
    assert _studies(now, _o1(arms=arms), _a1())[0]["status"] == status


def test_a1_counts_usable_days_and_moves_its_read_date():
    act = {"agent/picks": {"buys": 7, "sells": 2, "closed": 2, "open": 5, "costs_usd": 987.65},
           "agent/twin": {"buys": 11, "sells": 3, "closed": 3, "open": 8, "costs_usd": 876.54}}
    a1st = _a1(marked_sessions=6, activity=act,
               null_marks=[{"date": "2027-01-08", "reason": "no usable price: DDD"},
                           {"date": "2027-01-14", "reason": "no usable price: DDD"}],
               missed_marks=["2027-01-13"], missed_decisions=["2027-01-13"], decisions_not_used=["2027-01-12"])
    _o, a1, _b = _studies(_utc(2027, 1, 14), _o1(), a1st)
    assert a1["status"] == "collecting" and (a1["n_closed"], a1["n_open"]) == (5, 13)
    assert a1["sample"]["n"] == 6 and a1["control"]["id"] == "agent/twin"
    # Today's unusable value is still retried, so it is not a lost day yet.
    assert _facts(a1)["Days without a usable value"] == (2, "2027-01-08, 2027-01-13")
    assert _facts(a1)["Answers not used"] == (1, "2027-01-12")
    assert a1["readable_on"]["date"] == "2028-01-06"  # two lost days
    marked = _a1(marked_sessions=9, sessions=[{"date": "2027-01-14", "marked": True}])
    unmarked = _a1(marked_sessions=8, sessions=[{"date": "2027-01-14", "marked": False}])
    # Today counts once, whether or not its value is in yet.
    assert {_studies(_utc(2027, 1, 14), _o1(), s)[1]["readable_on"]["date"] for s in (marked, unmarked)} == {
        "2028-01-04"}
    done = _studies(_utc(2028, 1, 4), _o1(), _a1(marked_sessions=252))[1]
    assert done["status"] == "ready" and done["readable_on"]["reason"] == "read point reached"


def test_o1_and_a1_never_show_a_result():
    act = {a: {"buys": 1, "sells": 1, "closed": 1, "open": 0, "costs_usd": 987.65, "realized_pnl": 987.65}
           for a in ("agent/picks", "agent/twin")}
    trade = {"arm": "put", "status": "exited", "short_strike": 987.65, "d_pct": 987.65, "expiry": "2027-02-19"}
    o1, a1, b = _studies(_utc(2028, 6, 1), _o1(
        arms={"put": {"open": 0, "exited": 0, "closed": 24}, "spread": {"open": 0, "exited": 1, "closed": 9}},
        unfinished_trades=[trade], needs_operator=[trade], d_pct=987.65),
                         _a1(marked_sessions=300, activity=act, nav=987.65))
    assert "987" not in json.dumps(b["sections"][-1])
    for r in (o1, a1):
        assert r["status"] == "ready" and r["realized_pnl"] is None and r["verdict"] is None
        assert "withheld" in r["realized_pnl_reason"]
        assert all(a["verdict"] is None for a in r["arms"])


def test_o1_and_a1_degrade_alone_with_unknown_counts():
    o1, a1, b = _studies(_utc(2027, 2, 1), None, _a1(activity=None, activity_error="unreadable (OperationalError)"),
                         errors={"options_shadow": "OperationalError: no such table"})
    assert o1["status"] == "unavailable" and "no such table" in o1["status_reason"]
    assert (o1["n_closed"], o1["n_open"], o1["facts"], o1["sample"]) == (None, None, [], None)
    assert b["sources"]["options_shadow"]["ok"] is False and b["sources"]["agent_paper"]["ok"] is True
    assert a1["status"] == "collecting" and a1["n_closed"] is None and "unreadable" in a1["counts_reason"]
    # A malformed payload costs only its own row.
    o1, a1, _b = _studies(_utc(2027, 2, 1), {"arms": None}, _a1())
    assert o1["status"] == "unavailable" and a1["status"] == "collecting"


def test_a1_unknown_calendar_gives_null_counts_and_no_date(monkeypatch):
    from shared import market_hours

    monkeypatch.setattr(market_hours, "is_nyse_trading_day", lambda d: None)
    a1 = _studies(_utc(2027, 2, 1), _o1(), _a1(calendar_unknown=20))[1]
    assert all(v is None and why for v, why in _facts(a1).values())
    assert a1["readable_on"]["date"] is None and "calendar" in a1["readable_on"]["reason"] and a1["reads"] == []


def test_o1_and_a1_switched_off_are_paused():
    o1, a1, _b = _studies(_utc(2027, 2, 1), _o1(), _a1(enabled=False), enabled=False)
    assert o1["status"] == a1["status"] == "paused" and o1["status_reason"] and a1["status_reason"]


def test_o1_a_lost_recording_day_is_a_missed_day_not_a_missed_decision():
    missed = [{"session": "2026-12-28", "arm": "recorder", "phase": "snapshot", "reason": "no_cycle_in_window"},
              {"session": "2027-01-05", "arm": "put", "phase": "entry", "reason": "no_snapshot"}]
    o1, _a, _b = _studies(_utc(2027, 1, 6), _o1(snapshots=1, missing_sessions=["2027-01-05"], missed=missed), _a1())
    assert _facts(o1)["Days missed"] == (2, "2026-12-28, 2027-01-05")
    assert _facts(o1)["Decisions missed"] == (1, "2027-01-05")


def test_o1_unknown_calendar_gives_an_unknown_missed_count():
    o1, _a, _b = _studies(_utc(2027, 1, 6), _o1(calendar_unknown=True), _a1())
    value, why = _facts(o1)["Days missed"]
    assert value is None and "calendar" in why


@pytest.mark.parametrize("make,status", [(None, "not_started"), (b"not a database, just some bytes", "unavailable")])
def test_o1_without_a_database_has_not_started_but_an_unreadable_one_is_unavailable(tmp_path, monkeypatch, make, status):
    from data import options_snapshot_store as oss

    path = tmp_path / "o.db"
    if make:
        path.write_bytes(make * 100)
    monkeypatch.setattr(oss, "resolve_options_snapshot_database_url", lambda: (f"sqlite:///{path}", None))
    o1 = _row(sb.compute_lab_scoreboard(now=_utc(2026, 12, 28)), "standalone_study", "O1")
    assert o1["status"] == status and path.exists() is bool(make)  # reading never creates it


def test_o1_row_reads_the_real_store(tmp_path, monkeypatch):
    from data import options_snapshot_store as oss

    url = f"sqlite:///{tmp_path / 'o.db'}"
    monkeypatch.setattr(oss, "resolve_options_snapshot_database_url", lambda: (url, None))
    oss.OptionsSnapshotStore()  # creates the empty tables
    out = sb.compute_lab_scoreboard(now=_utc(2026, 12, 28))
    o1 = _row(out, "standalone_study", "O1")
    assert out["sources"]["options_shadow"]["ok"] is True and o1["status"] == "not_started"
    assert _facts(o1)["Days recorded"] == (0, None) and "recorded" not in o1["status_reason"]


# ---------------------------------------------------------------------------
# compute_lab_scoreboard (loaders)
# ---------------------------------------------------------------------------
def test_compute_never_raises_and_isolates_sources(monkeypatch):
    from pilots import rule_studies as rs

    def boom(*a, **k):
        raise RuntimeError("studies exploded")

    monkeypatch.setattr(rs, "compute_rule_studies", boom)
    monkeypatch.setattr(ex, "compute_experiments", lambda **k: _hub())
    monkeypatch.setattr(ex, "load_module_targets", lambda: copy.deepcopy(MODULE_TARGETS))
    out = sb.compute_lab_scoreboard(now=NOW)
    assert out["sources"]["rule_studies"]["ok"] is False
    assert "studies exploded" in _sec(out, "rule_study")["reason"]
    assert _sec(out, "main_pipeline")["rows"] and out["error"] is None


def test_compute_total_failure_is_an_honest_empty_payload(monkeypatch):
    monkeypatch.setattr(sb, "build_scoreboard", lambda *a, **k: (_ for _ in ()).throw(ValueError("nope")))
    out = sb.compute_lab_scoreboard(now=NOW)
    assert "nope" in out["error"] and out["summary"]["tests"] == 0
    assert [s["kind"] for s in out["sections"]] == [k for k, _l, _b in sb.SECTIONS]
    assert all(s["available"] is False for s in out["sections"])


def test_compute_real_helpers_on_the_temp_databases():
    """The real loaders against the per-test temp DBs: the shape holds and nothing raises."""
    out = sb.compute_lab_scoreboard(now=NOW)
    assert [s["kind"] for s in out["sections"]] == [k for k, _l, _b in sb.SECTIONS]
    assert _row(out, "main_pipeline", "main_pipeline")["id"] == "main_pipeline"
    json.dumps(out, allow_nan=False)
    assert _strategy  # fixture import sanity


# ---------------------------------------------------------------------------
# Batch review 13 (br007, br009, br010)
# ---------------------------------------------------------------------------
def _s2_with_control(live):
    card = _s2_card()
    card["preregistered"] = {**card["preregistered"], "control_setting": "PAPER_PIPELINE_ATR_STOP_MULTIPLE"}
    card["live_control_value"] = live
    return card


def test_control_label_shows_the_registered_arm_value_not_the_live_setting():
    """br007: paused on control_setting_changed (live 3.0, arm A registered
    2.5): the label must say arm A = 2.5 and flag the live 3.0 as differing."""
    rs = _rule_studies()
    rs["studies"] = [_s2_with_control(3.0)]
    label = _row(_board(rs=rs), "rule_study", "s2_atr_stop")["control"]["label"]
    assert label == "arm A = PAPER_PIPELINE_ATR_STOP_MULTIPLE 2.5 (live: 3, differs)"
    assert "(3)" not in label


def test_control_label_does_not_flag_an_equal_live_value():
    rs = _rule_studies()
    rs["studies"] = [_s2_with_control(2.5)]
    label = _row(_board(rs=rs), "rule_study", "s2_atr_stop")["control"]["label"]
    assert label == "arm A = PAPER_PIPELINE_ATR_STOP_MULTIPLE 2.5"


def test_control_label_for_a_sizing_study_labels_the_live_value_as_live():
    """A sizing study's arm values are the identity-only ATR multiple, not
    the probe setting's value: never shown as the arm's value."""
    card = _s2_with_control(0.02)
    card["kind"] = "sizing"
    card["preregistered"]["control_setting"] = "PAPER_PIPELINE_PROBE_WEIGHT"
    rs = _rule_studies()
    rs["studies"] = [card]
    label = _row(_board(rs=rs), "rule_study", "s2_atr_stop")["control"]["label"]
    assert label == "arm A; live PAPER_PIPELINE_PROBE_WEIGHT: 0.02"
    assert "2.5" not in label


@pytest.mark.parametrize("state", ["activation_unreadable", "activation_stale", "activation_orphan",
                                   "active", "something_new"])
def test_broken_or_cardless_queue_rows_are_unavailable_not_not_started(state):
    """br009: a broken activation holds a slot and collects nothing; an active
    queue row without a card reports nothing. Neither is 'not started'."""
    rs = _rule_studies()
    rs["queue"] = [{"study_id": "s9_probe", "title": "S9", "doc_path": "d.md", "state": state,
                    "reason": "activation record unreadable", "reasons": ["activation record unreadable"]}]
    q = _row(_board(rs=rs), "rule_study", "s9_probe")
    assert q["status"] == "unavailable"
    assert f"queue state {state}" in q["status_reason"]
    assert "activation record unreadable" in q["status_reason"]


@pytest.mark.parametrize("state", ["queued", "due"])
def test_waiting_queue_rows_stay_not_started(state):
    rs = _rule_studies()
    rs["queue"] = [{"study_id": "s9_probe", "title": "S9", "state": state, "reasons": []}]
    assert _row(_board(rs=rs), "rule_study", "s9_probe")["status"] == "not_started"


@pytest.mark.parametrize("target, expected", [(75, "the 75-trade target"), (None, "the track-record target")])
def test_main_readable_on_reason_interpolates_the_live_target(target, expected):
    """br010: the reason names the freeze target actually in force, never a
    re-typed 50 (and no number when the target is unreadable)."""
    rd = _payloads()["readiness"]
    rd["freeze"]["kelly_pace"] = {"status": "projected", "projected_date": "2027-01-15", "reason": None}
    rd["freeze"]["target_trades"] = target
    r = _row(_board(_hub(readiness=rd)), "main_pipeline", "main_pipeline")
    assert expected in r["readable_on"]["reason"]
    assert "50-trade" not in r["readable_on"]["reason"]


# ---------------------------------------------------------------------------
# A lab arm that has never traded, and the price checks (2026-12-26)
# ---------------------------------------------------------------------------
def test_a_running_lab_study_with_no_trade_yet_is_not_started():
    lab = _lab(stats={"lab/l1_momentum/raw": {"n": 4}}, opened={}, started=True)
    b = sb.build_scoreboard({"experiments": _hub(_utc(2026, 12, 26), lab=lab), "rule_studies": _rule_studies(),
                             "module_targets": MODULE_TARGETS}, {}, _utc(2026, 12, 26), switch_reader=lambda n: True)
    l8, l3, l5 = (_row(b, "lab", s) for s in ("L8", "L3", "L5"))
    assert l8["status"] == "not_started" and "first fill after its backtest read freezes" in l8["status_reason"]
    # L3's control arm reads "control"; the study is judged on the arm under test.
    assert l3["status"] == "not_started" and l3["status_reason"].startswith("L3: quality has no paper trade yet; paper from 2026-12-01")
    assert [a["status"] for a in l3["arms"]] == ["control", "not_started"]
    assert l5["status"] == "not_started"
    # L1's control has traded and its treatment has not: that is not collecting a comparison yet.
    assert _row(b, "lab", "L1")["status"] == "not_started"
    traded = _lab(stats={}, opened={"lab/l3_quality/quality": 90}, started=True)
    b2 = sb.build_scoreboard({"experiments": _hub(_utc(2027, 1, 5), lab=traded), "rule_studies": _rule_studies(),
                              "module_targets": MODULE_TARGETS}, {}, _utc(2027, 1, 5), switch_reader=lambda n: True)
    assert _row(b2, "lab", "L3")["status"] == "collecting"


def test_an_untraded_study_says_what_its_gate_decided():
    now = _utc(2027, 3, 1)
    decided = {"l2_ml_ranker": {"trades": False, "start": "2027-02-01", "reason": "IC gate: t 1.51, 3 required"},
               "l3_quality": {"trades": True, "start": "2027-01-04", "reason": "ok"},
               "l1_momentum": {"trades": True, "start": "2026-12-01", "reason": "ok"}}
    lab = _lab(stats={"lab/l1_momentum/raw": {"n": 4}, "lab/l1_momentum/managed": {"n": 2}}, started=True)
    b = sb.build_scoreboard({"experiments": _hub(now, lab=lab), "lab_decided": decided}, {}, now,
                            switch_reader=lambda n: True)
    l2, l3 = _row(b, "lab", "L2"), _row(b, "lab", "L3")
    assert (l2["status"], l2["status_reason"]) == ("skipped", "does not paper trade: IC gate: t 1.51, 3 required")
    assert l2["arms"][1]["status"] == "skipped"
    assert l3["status"] == "not_started"
    assert l3["status_reason"] == "passed its gate; waiting for its first fill day, on or after 2027-01-04"
    assert _row(b, "lab", "L1")["status"] == "collecting"  # a study that trades is never reworded


def test_an_unreadable_running_lab_ledger_is_unavailable_never_not_started():
    lab = {**_lab(started=True), "store_open": False}
    b = sb.build_scoreboard({"experiments": _hub(_utc(2026, 12, 26), lab=lab), "rule_studies": _rule_studies(),
                             "module_targets": MODULE_TARGETS}, {}, _utc(2026, 12, 26), switch_reader=lambda n: True)
    assert _row(b, "lab", "L8")["status"] == _row(b, "lab", "L3")["status"] == "unavailable"


def _price_board(payload, err=None):
    b = sb.build_scoreboard({"experiments": _hub(), "price_checks": payload}, {"price_checks": err}, NOW,
                            switch_reader=lambda n: True)
    return b, _sec(b, "lab")["price_checks"]


def test_price_checks_count_every_case_and_name_only_the_newest():
    case = {"symbol": "ABC", "date": "2021-03-29", "adj_return": 0.1176, "raw_return": -0.0044, "liquid": 1}
    b, p = _price_board({"cases": [case] * 12, "coverage": {"checked": 40, "pending": 3, "open_unmeasured": 2,
                                                          "latest_checked_utc": "2026-12-26T19:09:26+00:00"}})
    assert (p["open"], p["checked"], p["pending"], p["reason"]) == (12, 40, 3, None)
    assert len(p["cases"]) == sb.MAX_PRICE_CASES and p["unmeasured"] == 2
    assert p["cases"][0] == {"symbol": "ABC", "date": "2021-03-29", "adj_return": 0.1176, "raw_return": -0.0044}
    assert b["sources"]["price_checks"] == {"ok": True, "reason": None}


def test_unreadable_price_checks_are_null_with_the_reason_never_zero():
    b, p = _price_board(None, "OperationalError: unable to open database file")
    assert p["open"] is None and p["checked"] is None and "unable to open" in p["reason"]
    assert b["sources"]["price_checks"]["ok"] is False


def test_price_checks_come_from_the_real_bar_store(tmp_path, monkeypatch):
    import sqlite3
    from contextlib import closing
    from data import eod_bar_store as ebs
    from data import eod_jump_check as ejc

    db, real = tmp_path / "bars.db", ebs.EodBarStore
    monkeypatch.setattr(ebs, "EodBarStore", lambda: real(db_path=db))
    p = _sec(sb.compute_lab_scoreboard(now=NOW), "lab")["price_checks"]
    assert (p["open"], p["checked"], p["reason"]) == (0, 0, None) and not db.exists()  # reading creates nothing
    with closing(sqlite3.connect(db)) as conn, conn:
        for ddl in ejc.DDL:
            conn.execute(ddl)
        conn.executemany("INSERT INTO eod_jump_log (symbol, date, adj_return, raw_return, liquid, first_seen_utc) "
                         "VALUES (?, ?, 0.12, -0.01, ?, 'x')", [("AAA", "2024-01-03", 1), ("BBB", "2025-01-03", 1),
                                                                ("CCC", "2025-02-03", None)])
    p = _sec(sb.compute_lab_scoreboard(now=NOW), "lab")["price_checks"]
    assert (p["open"], p["unmeasured"]) == (2, 1)
    assert [c["symbol"] for c in p["cases"]] == ["BBB", "AAA"]  # newest first
    db.write_bytes(b"not a database" * 100)
    p = _sec(sb.compute_lab_scoreboard(now=NOW), "lab")["price_checks"]
    assert p["open"] is None and p["reason"]
