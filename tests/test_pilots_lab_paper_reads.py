"""The Scoreboard's saved paper reads (pilots/lab_paper_read_results.py).

The saved files here are written by the REAL nightly readers (the worlds of their own tests), so these tests also pin the
loader to the readers' file formats. Offline; every file is under ``tmp_path``.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

import pytest

from execution import lab_registry as lr
from pilots import lab_paper_read_results as res
from pilots import lab_scoreboard as sb
from scripts import lab_paper_read as pr
from scripts import paper_study_reads as ps
from tests.test_lab_paper_read_runner import END, EW as FID_EW, LOSERS, START as FID_START, clean, fail_then_restart, second_window, world  # noqa: F401
from tests.test_paper_study_reads import (
    ARM,
    EDGE,
    EW,
    GROUP,
    START,
    Store,
    a1_exposed,
    a1_marks,
    daily_marks,
    out,  # noqa: F401
    reader,
    trade,
    weekday,
    write,
)
from tests.test_pilots_lab_scoreboard import MODULE_TARGETS, _a1, _hub, _o1, _row, _rule_studies

STUDY = next(s for s in lr.LAB_STUDIES if s.group == GROUP)
RECORD = {"trades": True, "start": START.isoformat(), "edge_read": EDGE.isoformat(), "fidelity_read": "2027-04-01",
          "reason": "ok"}


def load(output_dir, record=RECORD):
    decided = None if record is None else {GROUP: record}
    return res.load_paper_reads(output_dir, lr.LAB_STUDIES, decided)


def group(output_dir, record=RECORD):
    return load(output_dir, record)["lab"][GROUP]


def board(output_dir, now, record=RECORD, payloads=None):
    decided = None if record is None else {GROUP: record}
    return sb.build_scoreboard({"experiments": _hub(now), "rule_studies": _rule_studies(), "module_targets": MODULE_TARGETS,
                                "lab_decided": decided, "paper_reads": load(output_dir, record), **(payloads or {})},
                               {}, now, switch_reader=lambda n: True)


def noon(d):
    return datetime(d.year, d.month, d.day, 16, tzinfo=timezone.utc)


def test_before_any_saved_read_nothing_is_shown_and_both_dates_stand(tmp_path):
    info = group(tmp_path)
    assert info["saved"] == [] and info["due"] == {"fidelity": "2027-04-01", "edge": EDGE.isoformat()}
    row = _row(board(tmp_path, noon(date(2027, 2, 1))), "lab", STUDY.study_id)
    assert row["paper_reads"] == []
    assert (row["readable_on"]["date"], row["readable_on"]["kind"], row["readable_on"]["latest"]) == (
        "2027-04-01", "fidelity read", EDGE.isoformat())
    assert [r["kind"] for r in row["reads"]] == ["fidelity read", "edge read"]
    loaded = load(tmp_path)
    assert loaded["a1"] == {"saved": [], "final": False, "second_look": False, "unreadable": False}
    assert loaded["o1"] == {"saved": [], "final": False, "second_look": False, "unreadable": False}


def test_a_date_that_has_arrived_without_a_saved_read_says_so(tmp_path):
    row = _row(board(tmp_path, noon(date(2027, 4, 10))), "lab", STUDY.study_id)
    assert row["readable_on"]["date"] == "2027-04-01" and "no read is saved yet" in row["readable_on"]["reason"]


def test_a_passed_fidelity_read_is_shown_and_the_next_date_is_the_edge_read(clean):  # noqa: F811
    clean.run()
    info = group(clean.out, {**RECORD, "fidelity_read": "2027-04-01"})
    (block,) = info["saved"]
    assert (block["kind"], block["label"], block["tone"]) == ("fidelity", "Passed", "good")
    assert FID_START.isoformat() in block["headline"] and END.isoformat() in block["headline"]
    assert len(block["details"]) == 8 and any(d.startswith(f"{LOSERS}, same holdings: passed") for d in block["details"])
    assert any(d.startswith(f"{FID_EW}, trading cost: passed") for d in block["details"])
    assert info["due"] == {"fidelity": None, "edge": EDGE.isoformat()}


def test_a_failed_read_has_no_next_date_until_the_clock_is_restarted(world):  # noqa: F811
    world.rebalance(LOSERS, FID_START, qty=(25.0, 40.0))
    world.rebalance(FID_EW, FID_START)
    for sid in (LOSERS, FID_EW):
        world.series(sid)
    world.run()
    info = group(world.out)
    assert info["saved"][0]["label"] == "Failed" and info["saved"][0]["tone"] == "warn"
    assert any("same holdings: FAILED" in d for d in info["saved"][0]["details"])
    assert info["due"] == {"fidelity": None, "edge": None} and "--restart" in info["note"]
    row = _row(board(world.out, noon(date(2027, 4, 5))), "lab", STUDY.study_id)
    assert row["readable_on"]["date"] is None and "--restart" in row["readable_on"]["reason"] and row["reads"] == []


def test_a_restart_gives_both_dates_and_the_second_read_is_shown_beside_the_first(world):  # noqa: F811
    restarted = fail_then_restart(world)
    info = group(world.out)
    moved = EDGE + (date.fromisoformat(restarted["from"]) - FID_START)
    assert info["due"] == {"fidelity": restarted["read_date"], "edge": moved.isoformat()} and info["why"] == "moved by the clock restart"
    second_window(world, [("BBB", "buy", 10.0)])
    world.run(date(2027, 7, 8))
    info = group(world.out)
    assert [b["title"] for b in info["saved"]] == ["3-month fidelity read", "3-month fidelity read, second attempt"]
    assert [b["label"] for b in info["saved"]] == ["Failed", "Passed"]
    assert info["due"] == {"fidelity": None, "edge": moved.isoformat()}


def test_an_adopted_edge_read_decides_the_row(out):  # noqa: F811
    daily_marks(0.002)
    reader(out, EDGE).run()
    info = group(out)
    block = info["saved"][-1]
    assert (block["label"], block["tone"]) == ("Adopt", "good") and info["edge_outcome"] == "adopt"
    assert block["headline"].startswith(f"{ARM} minus {EW}: +") and "nothing changes by itself" in block["headline"]
    # This world's fidelity file is a stub: shown as unreadable, not as due again, and it does not hide the edge read.
    assert info["due"] == {"fidelity": None, "edge": None}
    row = _row(board(out, noon(EDGE)), "lab", STUDY.study_id)
    assert [b["label"] for b in row["paper_reads"]] == ["Unreadable", "Adopt"]
    assert row["realized_pnl"] is None and row["realized_pnl_reason"] == sb.SAVED_PNL_REASON
    assert row["status"] == "decided" and "adopt" in row["status_reason"]  # even with no trade in this ledger's counts
    assert not any("None" in d for b in row["paper_reads"] for d in [b["headline"], *b["details"]])


def test_a_dropped_edge_read_says_nothing_changes_by_itself(out):  # noqa: F811
    daily_marks(-0.002)
    reader(out, EDGE).run()
    block = group(out)["saved"][-1]
    assert (block["label"], block["tone"]) == ("Drop", "warn") and "keep trading until you stop them" in block["headline"]


def test_an_inconclusive_edge_read_is_due_again_a_year_later(out, monkeypatch):  # noqa: F811
    from scripts import lab_guards

    monkeypatch.setattr(lab_guards, "guard_report", lambda *a, **k: {"groups": {GROUP: {
        "holm": {"passes": False}, "lottery": {"passes": True, "measurable": True}}}})
    daily_marks(0.002, end=EDGE.replace(year=2028))
    reader(out, EDGE).run()
    info = group(out)
    assert info["saved"][-1]["label"] == "Inconclusive" and info["due"]["edge"] == "2028-11-30"
    assert "inconclusive" in info["why"] and "restart" not in info["why"]  # no clock was restarted
    reader(out, EDGE.replace(year=2028)).run()
    info = group(out)
    assert info["saved"][-1]["title"] == "12-month read, reading 2" and info["due"]["edge"] == "2029-11-30"


def test_a_twice_failed_drop_has_no_paper_numbers_and_says_so(out):  # noqa: F811
    write(pr.read_file(out, GROUP), {"passes": False, "window_start": START.isoformat()})
    write(pr.restart_file(out, GROUP), {"from": START.isoformat()})
    write(pr.read_file(out, GROUP, 2), {"passes": False, "window_start": START.isoformat()})
    reader(out, EDGE).run()
    block = group(out)["saved"][-1]
    assert block["label"] == "Drop" and block["headline"].startswith("No paper comparison was measured.")


@pytest.mark.parametrize("text", ["{not json", "[]", '{"passes": "yes"}', '{"passes": true}', '{"outcome": "maybe"}'])
def test_an_unreadable_saved_read_is_shown_as_unreadable_never_as_a_result(tmp_path, text):
    for path in (pr.read_file(tmp_path, GROUP), ps.edge_file(tmp_path, GROUP, 1), ps.a1_file(tmp_path, 1),
                 ps.o1_file(tmp_path)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)
    loaded = load(tmp_path)
    for info in (loaded["lab"][GROUP], loaded["a1"], loaded["o1"]):
        assert info["saved"] and all(b["label"] == "Unreadable" for b in info["saved"])
        assert str(tmp_path) not in json.dumps(info)
    assert loaded["a1"]["final"] is False and loaded["o1"]["final"] is False
    assert loaded["lab"][GROUP]["edge_outcome"] is None and loaded["lab"][GROUP]["due"]["edge"] is None


def test_one_bad_study_leaves_the_others_alone(tmp_path):
    ps.edge_file(tmp_path, GROUP, 1).parent.mkdir(parents=True)
    ps.edge_file(tmp_path, GROUP, 1).write_text("{")
    loaded = load(tmp_path)
    assert loaded["lab"]["l1_momentum"]["saved"] == []


def test_without_the_eligibility_records_saved_reads_still_show_and_rows_keep_their_dates(out):  # noqa: F811
    daily_marks(0.002)
    reader(out, EDGE).run()
    info = group(out, record=None)
    assert info["saved"] and info["due"] is None
    row = _row(board(out, noon(EDGE), record=None), "lab", STUDY.study_id)
    assert row["paper_reads"] and row["readable_on"]["date"] is not None


def test_a_saved_final_a1_read_decides_its_row(tmp_path):
    days = a1_marks(tmp_path, 252, 0.01, 0.0)
    reader(tmp_path, days[-1]).run()
    info = load(tmp_path)["a1"]
    assert info["final"] is True and info["saved"][0]["label"] == "Better" and len(info["saved"][0]["details"]) == 4
    row = _row(board(tmp_path, noon(days[-1])), "standalone_study", "A1")
    assert (row["status"], row["status_reason"]) == ("decided", "its read is saved, below")
    assert row["readable_on"]["date"] is None and row["reads"] == []


def test_an_inconclusive_a1_first_look_moves_the_target_to_504(tmp_path):
    days = a1_marks(tmp_path, 252, 0.01, 0.0, planned=False)
    reader(tmp_path, days[-1]).run()
    info = load(tmp_path)["a1"]
    assert info["final"] is False and info["second_look"] is True
    assert info["saved"][0]["label"] == "Inconclusive" and "A second look follows." in info["saved"][0]["headline"]
    status = _a1(marked_sessions=252)
    row = _row(board(tmp_path, noon(days[-1]), payloads={"agent_paper": status}), "standalone_study", "A1")
    assert row["status"] == "collecting" and "504" in row["status_reason"]


def test_o1_numbers_are_shown_only_from_the_saved_file(tmp_path):
    rows = [trade(i) for i in range(24)]
    before = _row(board(tmp_path, noon(date(2028, 12, 1))), "standalone_study", "O1")
    assert before["paper_reads"] == [] and "d_pct" not in json.dumps(before)
    reader(tmp_path, date(2028, 12, 1), options_store=lambda: Store(rows)).run()
    row = _row(board(tmp_path, noon(date(2028, 12, 1))), "standalone_study", "O1")
    (block,) = row["paper_reads"]
    assert (block["label"], block["tone"], row["status"]) == ("Numbers saved", "neutral", "decided")
    assert "no verdict" in block["headline"] and any(d.startswith("put: 24 closed") for d in block["details"])
    assert "spread: no closed trade, so nothing to measure" in block["details"]
    assert not any("measured%" in d or "None" in d for d in block["details"])


def test_the_loader_opens_no_ledger_mark_or_progress_file(tmp_path, monkeypatch):
    """Blindness by construction: plant a marker everywhere an unfrozen comparison lives and look for it."""
    days = a1_marks(tmp_path, 100, 0.01, 0.0)
    progress = pr.progress_file(tmp_path)
    write(progress, {"as_of": days[-1].isoformat(), "groups": {GROUP: {"state": "before_read", "d_t": 0.123456789}}})
    write(tmp_path / "lab_studies" / f"{GROUP}_backtest.json", {"primary_read": {"d_t": {"mean_daily": 0.123456789}}})
    for name in ("read_navs", "read_disclosures"):
        monkeypatch.setattr(ps, name, lambda *a, **k: pytest.fail("the loader read the lab ledger"))
    real = pr._strict_json
    opened = []
    monkeypatch.setattr(pr, "_strict_json", lambda p: opened.append(p.name) or real(p))
    loaded = load(tmp_path)
    assert "0.123456789" not in json.dumps(loaded)
    assert not [n for n in opened if "progress" in n or "marks" in n or "backtest" in n or "eligibility" in n]
    assert all(info["saved"] == [] for info in loaded["lab"].values()) and loaded["a1"]["saved"] == []


@pytest.mark.parametrize("status,expected", [("collecting", "decided"), ("ready", "decided"), ("not_started", "decided"),
                                             ("paused", "paused"), ("unavailable", "unavailable")])
def test_a_final_edge_read_never_hides_a_pause_or_an_unreadable_ledger(status, expected):
    row = sb._blank_row("L5", "lab", "L5", group=GROUP, sleeve_id=None)
    row["status"] = status
    sb._apply_paper_reads(row, {"saved": [{"kind": "edge"}], "edge_outcome": "drop", "due": None}, "2027-12-01")
    assert row["status"] == expected


@pytest.mark.parametrize("reading", [1, 2])
def test_an_unreadable_edge_read_never_says_every_read_is_saved(out, monkeypatch, reading):  # noqa: F811
    from scripts import lab_guards

    monkeypatch.setattr(lab_guards, "guard_report", lambda *a, **k: {"groups": {GROUP: {
        "holm": {"passes": False}, "lottery": {"passes": True, "measurable": True}}}})
    write(pr.read_file(out, GROUP), {"passes": True, "window_start": START.isoformat(), "window_end": "2027-04-01", "sleeves": {}})
    if reading == 2:  # reading 1 is inconclusive, so more reads are still to come
        daily_marks(0.002)
        reader(out, EDGE).run()
    ps.edge_file(out, GROUP, reading).parent.mkdir(parents=True, exist_ok=True)
    ps.edge_file(out, GROUP, reading).write_text("{torn")
    row = _row(board(out, noon(date(2029, 1, 5))), "lab", STUDY.study_id)
    assert row["readable_on"]["date"] is None
    assert "cannot be read" in row["readable_on"]["reason"] and "every registered read" not in row["readable_on"]["reason"]


@pytest.mark.parametrize("which", ["o1", "a1_1", "a1_2"])
def test_an_unreadable_a1_or_o1_read_is_never_due_or_not_run(tmp_path, which):
    if which == "a1_2":
        days = a1_marks(tmp_path, 252, 0.01, 0.0, planned=False)
        reader(tmp_path, days[-1]).run()
    path = {"o1": ps.o1_file(tmp_path), "a1_1": ps.a1_file(tmp_path, 1), "a1_2": ps.a1_file(tmp_path, 2)}[which]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{torn")
    sid = "O1" if which == "o1" else "A1"
    status = {"options_shadow": _o1()} if which == "o1" else {"agent_paper": _a1(marked_sessions=504)}
    row = _row(board(tmp_path, noon(date(2029, 3, 1)), payloads=status), "standalone_study", sid)
    assert (row["status"], row["status_reason"]) == ("unavailable", sb.UNREADABLE_READ_REASON)
    assert row["readable_on"]["date"] is None and row["reads"] == []


def test_a1_keeps_the_504_target_once_the_second_look_is_saved(tmp_path):
    for n in (252, 504):
        days = a1_marks(tmp_path, n, 0.01, 0.0, planned=False)
        reader(tmp_path, days[-1]).run()
    info = load(tmp_path)["a1"]
    assert info["final"] is True and info["second_look"] is True
    row = _row(board(tmp_path, noon(days[-1]), payloads={"agent_paper": _a1(marked_sessions=504)}), "standalone_study", "A1")
    assert row["status"] == "decided" and row["sample"]["planned_n"] == 504


@pytest.mark.parametrize("thin_days,said", [(80, True), (20, False)])
def test_a1_says_when_the_adjusted_figure_was_not_counted(tmp_path, thin_days, said):
    days = a1_exposed(tmp_path, 252, extra=0.004, thin_days=thin_days)
    reader(tmp_path, days[-1]).run()
    (block,) = load(tmp_path)["a1"]["saved"]
    assert any("not counted:" in d for d in block["details"]) is said


def test_studies_without_a_paper_arm_are_never_read_and_a_broken_folder_claims_no_file(tmp_path):
    (tmp_path / "lab_studies").write_text("a file where the folder should be")
    loaded = load(tmp_path)
    no_arms = [s.group for s in lr.LAB_STUDIES if not s.arms]
    assert no_arms and all(loaded["lab"][g]["saved"] == [] for g in no_arms)
    text = json.dumps(loaded)
    assert "could not be loaded" in text and "A saved read exists" not in text and str(tmp_path) not in text
    assert loaded["a1"]["unreadable"] is True and loaded["o1"]["unreadable"] is True


@pytest.mark.parametrize("name,record,drop", [
    ("fidelity", {"passes": True, "window_start": "2027-01-04", "window_end": "2027-04-01", "sleeves": {}}, "window_start"),
    ("edge", {"outcome": "adopt", "treatment": "t", "control": "c", "paper": None}, "treatment"),
    ("o1", {"trigger": "x", "through": "2028-01-01", "arms": {}}, "through"),
])
@pytest.mark.parametrize("how", ["absent", "null"])
def test_a_missing_headline_field_is_unreadable_never_the_word_none(tmp_path, name, record, drop, how):
    path = {"fidelity": pr.read_file(tmp_path, GROUP), "edge": ps.edge_file(tmp_path, GROUP, 1), "o1": ps.o1_file(tmp_path)}[name]
    write(path, {k: v for k, v in record.items() if k != drop} if how == "absent" else {**record, drop: None})
    loaded = load(tmp_path)
    (block,) = loaded["o1"]["saved"] if name == "o1" else loaded["lab"][GROUP]["saved"]
    assert block["label"] == "Unreadable" and "None" not in json.dumps(block)


def test_missing_counts_read_not_measured_and_a_lone_surrogate_cannot_break_the_response(tmp_path):
    write(ps.o1_file(tmp_path), {"trigger": "\ud800", "through": "2028-01-01",
                                 "arms": {"put": {"closed": 3, "d_pct": {}, "d_raw_pct": {}}}})
    (block,) = load(tmp_path)["o1"]["saved"]
    json.dumps(block, ensure_ascii=False).encode("utf-8")  # what the API's response does
    assert "above zero not measured of not measured" in block["details"][0] and "None" not in json.dumps(block)
