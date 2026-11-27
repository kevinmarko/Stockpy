"""Tests for scripts/lab_guards.py: the lab's two guards from frozen reads."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from scripts import lab_backtest as bt
from scripts import lab_guards as lg


def _read(study, p, *, control="equal_weight", e_t=0.05, start="2010-02-01", end="2026-10-30"):
    return {
        "study": study,
        "labels": {"treatment": "t", "control": control},
        "comparison_start": start,
        "primary_read": {"d_t": {"p_better": p, "mean_annualized": e_t, "end": end}},
    }


def _freeze(out: Path, report):
    path = lg.frozen_path(out, report["study"])
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(report), encoding="utf-8")


def _lottery(out: Path, windows):
    _freeze(out, {"study": lg.LOTTERY_FILE, "windows": windows})


def test_family_is_l1_to_l8_and_matches_the_runner():
    assert lg.GUARD_GROUP_FILES == bt.LOTTERY_GROUP_FILES
    assert len(lg.GUARD_GROUP_FILES) == 8
    assert lg.LOTTERY_FILE not in lg.GUARD_GROUP_FILES
    for name in lg.GUARD_GROUP_FILES + (lg.LOTTERY_FILE,):
        assert (Path(__file__).resolve().parent.parent / "docs" / "experiments" / f"{name}.md").exists()


def test_nothing_frozen_every_group_unread_and_nothing_passes(tmp_path):
    g = lg.guard_report(tmp_path)
    assert g["m"] == 8 and g["lottery_read"] == "not frozen"
    for row in g["groups"].values():
        assert row["read"] == "not frozen"
        assert row["holm"]["p"] == 1.0 and not row["holm"]["passes"]
        assert not row["lottery"]["passes"] and not row["both_pass"]


def test_both_guards_from_frozen_reads(tmp_path):
    _freeze(tmp_path, _read("l5_short_term_reversal", 0.004, e_t=0.06))
    _freeze(tmp_path, _read("l6_low_volatility", 0.2, e_t=0.01))
    _lottery(tmp_path, {
        "l5_short_term_reversal": {"start": "2010-02-01", "end": "2026-10-30", "p90_e_t_mean_annualized": 0.04},
        "l6_low_volatility": {"start": "2010-02-01", "end": "2026-10-30", "p90_e_t_mean_annualized": 0.04},
    })
    g = lg.guard_report(tmp_path)
    l5, l6 = g["groups"]["l5_short_term_reversal"], g["groups"]["l6_low_volatility"]
    assert l5["holm"]["passes"] and l5["holm"]["threshold"] == pytest.approx(0.00625)
    assert l5["lottery"]["passes"] and l5["both_pass"]
    assert not l6["holm"]["passes"] and not l6["lottery"]["passes"] and not l6["both_pass"]
    text = "\n".join(lg.guard_lines(g))
    assert "l5_short_term_reversal: Holm rank 1" in text and "both: PASS" in text
    assert "not an adoption" in text


def test_lottery_bar_needs_the_same_window_and_an_equal_weight_e_t(tmp_path):
    _freeze(tmp_path, _read("l5_short_term_reversal", 0.001, start="2010-02-01"))
    _freeze(tmp_path, _read("l1_momentum", 0.001, control="raw"))
    _lottery(tmp_path, {"l5_short_term_reversal": {"start": "2011-01-03", "end": "2026-10-30",
                                                   "p90_e_t_mean_annualized": 0.0}})
    g = lg.guard_report(tmp_path)
    l5 = g["groups"]["l5_short_term_reversal"]["lottery"]
    assert not l5["passes"] and "not the same window" in l5["reason"]
    l1 = g["groups"]["l1_momentum"]["lottery"]
    assert not l1["passes"] and "not lab/control/equal_weight" in l1["reason"]
    assert "no window for this group" in l1["reason"]


def test_unreadable_files_fail_closed_and_are_reported(tmp_path):
    path = lg.frozen_path(tmp_path, "l3_quality")
    path.parent.mkdir(parents=True)
    path.write_text("{not json", encoding="utf-8")
    lg.frozen_path(tmp_path, lg.LOTTERY_FILE).write_text("[]", encoding="utf-8")
    _freeze(tmp_path, _read("l6_low_volatility", 0.001))
    g = lg.guard_report(tmp_path)
    assert g["groups"]["l3_quality"]["read"].startswith("unreadable")
    assert not g["groups"]["l3_quality"]["holm"]["passes"]
    assert g["lottery_read"].startswith("unreadable")
    l6 = g["groups"]["l6_low_volatility"]
    assert l6["holm"]["passes"] and not l6["lottery"]["passes"]
    assert "L9's frozen read is unreadable" in l6["lottery"]["reason"]


def test_current_read_replaces_its_frozen_file_and_must_be_in_the_family(tmp_path):
    _freeze(tmp_path, _read("l5_short_term_reversal", 0.9))
    cur = _read("l5_short_term_reversal", 0.003)
    g = lg.guard_report(tmp_path, current=("l5_short_term_reversal", cur))
    row = g["groups"]["l5_short_term_reversal"]
    assert row["read"] == "this read (not frozen yet)" and row["holm"]["p"] == 0.003
    with pytest.raises(ValueError):
        lg.guard_report(tmp_path, current=(lg.LOTTERY_FILE, cur))


def test_cli_reads_files_only_and_writes_nothing(tmp_path, capsys):
    _freeze(tmp_path, _read("l8_value", 0.002))
    before = sorted(p.name for p in (tmp_path / "lab_studies").iterdir())
    assert lg.main(["--output-dir", str(tmp_path)]) == 0
    assert "l8_value: Holm rank 1" in capsys.readouterr().out
    assert lg.main(["--output-dir", str(tmp_path), "--json"]) == 0
    assert json.loads(capsys.readouterr().out)["m"] == 8
    assert sorted(p.name for p in (tmp_path / "lab_studies").iterdir()) == before


# -- guard inputs and per-group L9 windows (lab scheduler PR, 2026-11-27) ----

def _gi(start, e_t=0.05, end="2026-10-30", reason=None):
    gi = {"window_start": start, "d_t": {"mean_annualized": e_t, "end": end}}
    if reason:
        gi = {"window_start": start, "reason": reason}
    return {"e_t_vs_equal_weight": gi}


def test_a_guard_input_makes_an_l1_style_read_measurable_on_l9s_window(tmp_path):
    rep = _read("l1_momentum", 0.001, control="raw", start="2005-06-01")
    rep["guard_inputs"] = _gi("2006-01-05", e_t=0.06)
    _freeze(tmp_path, rep)
    _lottery(tmp_path, {"l1_momentum": {"start": "2006-01-05", "end": "2026-10-30",
                                        "p90_e_t_mean_annualized": 0.04}})
    b = lg.guard_report(tmp_path)["groups"]["l1_momentum"]["lottery"]
    assert b["measurable"] and b["passes"]


def test_a_guard_input_on_another_window_or_unavailable_fails_closed(tmp_path):
    rep = _read("l1_momentum", 0.001, control="raw", start="2005-06-01")
    rep["guard_inputs"] = _gi("2006-02-01")
    _freeze(tmp_path, rep)
    _lottery(tmp_path, {"l1_momentum": {"start": "2006-01-05", "end": "2026-10-30",
                                        "p90_e_t_mean_annualized": 0.04}})
    b = lg.guard_report(tmp_path)["groups"]["l1_momentum"]["lottery"]
    assert not b["measurable"] and "not the same window" in b["reason"]
    rep["guard_inputs"] = _gi("2006-01-05", reason="unavailable: not invested")
    _freeze(tmp_path, rep)
    b = lg.guard_report(tmp_path)["groups"]["l1_momentum"]["lottery"]
    assert not b["measurable"] and "not invested" in b["reason"]
    # A guard window before the comparison start is refused.
    rep["guard_inputs"] = _gi("2005-01-01")
    _freeze(tmp_path, rep)
    assert not lg.guard_report(tmp_path)["groups"]["l1_momentum"]["lottery"]["measurable"]


def test_l5_guard_input_wins_over_its_primary_d_t(tmp_path):
    rep = _read("l5_short_term_reversal", 0.001, e_t=0.10, start="2005-06-01")
    rep["guard_inputs"] = _gi("2006-01-05", e_t=0.02)
    _freeze(tmp_path, rep)
    _lottery(tmp_path, {"l5_short_term_reversal": {"start": "2006-01-05", "end": "2026-10-30",
                                                   "p90_e_t_mean_annualized": 0.04}})
    b = lg.guard_report(tmp_path)["groups"]["l5_short_term_reversal"]["lottery"]
    assert b["measurable"] and not b["passes"]          # 2% on L9's window, not 10% on its own


def test_a_group_frozen_after_l9_uses_its_window_file(tmp_path):
    _lottery(tmp_path, {})                                   # L9 frozen before the group
    _freeze(tmp_path, _read("l6_low_volatility", 0.001, e_t=0.06))
    b = lg.guard_report(tmp_path)["groups"]["l6_low_volatility"]["lottery"]
    assert not b["measurable"] and "frozen before" in b["reason"]
    path = lg.lottery_window_path(tmp_path, "l6_low_volatility")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"group": "l6_low_volatility", "window": {
        "start": "2010-02-01", "end": "2026-10-30", "p90_e_t_mean_annualized": 0.04}}))
    b = lg.guard_report(tmp_path)["groups"]["l6_low_volatility"]["lottery"]
    assert b["measurable"] and b["passes"]
    # A file for another group, or an unreadable one, never passes.
    path.write_text(json.dumps({"group": "l5_short_term_reversal", "window": {}}))
    b = lg.guard_report(tmp_path)["groups"]["l6_low_volatility"]["lottery"]
    assert not b["measurable"] and "unreadable" in b["reason"]


def test_the_groups_window_file_beats_l9s_frozen_read(tmp_path):
    """Batch review #9: the file was computed on the group's own bars and end;
    L9's frozen read may end earlier (a group frozen on a later night)."""
    _freeze(tmp_path, _read("l6_low_volatility", 0.001, e_t=0.06))
    _lottery(tmp_path, {"l6_low_volatility": {"start": "2010-02-01", "end": "2026-10-30",
                                              "p90_e_t_mean_annualized": 0.08}})
    path = lg.lottery_window_path(tmp_path, "l6_low_volatility")
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"group": "l6_low_volatility", "window": {
        "start": "2010-02-01", "end": "2026-10-30", "p90_e_t_mean_annualized": 0.01}}))
    b = lg.guard_report(tmp_path)["groups"]["l6_low_volatility"]["lottery"]
    assert b["measurable"] and b["passes"]          # 6% beats the file's 1%, not L9 read's 8%
    # A window file that ends elsewhere is unavailable, never replaced by L9's read.
    path.write_text(json.dumps({"group": "l6_low_volatility", "window": {
        "start": "2010-02-01", "end": "2026-09-30", "p90_e_t_mean_annualized": 0.01}}))
    b = lg.guard_report(tmp_path)["groups"]["l6_low_volatility"]["lottery"]
    assert not b["measurable"] and "not the same window" in b["reason"]
