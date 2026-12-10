"""tests/test_pilots_lab_scoreboard.py -- pilots/lab_scoreboard.py (``GET /strategy/lab-scoreboard``).

The scoreboard re-composes the Experiments hub, the rule-study cards and the lab registry, so
the tests build the hub payload with the real ``pilots.experiments.build_experiments`` (fixtures
shared with ``tests/test_pilots_experiments.py``) and feed it to the pure
:func:`pilots.lab_scoreboard.build_scoreboard`. They pin: the five sections, per-row
fields, each degraded source, and the no-peek rules (counts and status only for rule-study and
lab rows; a module sleeve's P&L only after M1's read is frozen; a verdict only from a frozen read).
"""
from __future__ import annotations

import copy
import json
from datetime import datetime, timezone

import pytest

from execution import lab_registry as lr
from pilots import experiments as ex
from pilots import lab_scoreboard as sb
from tests.test_pilots_experiments import (
    NOW, _lab, _m1_collecting, _payloads, _promotions, _rule_studies, _s2_card, _s3_card, _strategy,
)

MODULE_TARGETS = {"sleeves": {"module/value": None, "module/quality": "no scored universe this cycle",
                              "module/momentum": "market closed", "module/control_random": None},
                  "session_date": "2026-11-26", "note": None}


def _hub(**over):
    base = dict(lab_registry={"sleeves": lr.planned_sleeve_dicts()}, module_sleeve_targets=MODULE_TARGETS)
    base.update(over)
    payloads = _payloads(**base)
    return ex.build_experiments(payloads, {k: None for k in payloads}, NOW)


def _board(hub=None, *, rs=None, targets=MODULE_TARGETS, ex_err=None, rs_err=None, targets_err=None, **hub_over):
    payloads = {"experiments": hub if hub is not None else _hub(**hub_over),
                "rule_studies": rs if rs is not None else _rule_studies(),
                "module_targets": targets}
    errors = {"experiments": ex_err, "rule_studies": rs_err, "module_targets": targets_err}
    return sb.build_scoreboard(payloads, errors, NOW, switch_reader=lambda name: True)


def _sec(board, kind):
    return next(s for s in board["sections"] if s["kind"] == kind)


def _row(board, kind, rid):
    return next(r for r in _sec(board, kind)["rows"] if r["id"] == rid)


# ---------------------------------------------------------------------------
# shape
# ---------------------------------------------------------------------------
def test_five_sections_in_fixed_order_and_json_safe():
    b = _board()
    assert [s["kind"] for s in b["sections"]] == ["main_pipeline", "forward_test", "module_sleeve",
                                                  "rule_study", "lab"]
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
