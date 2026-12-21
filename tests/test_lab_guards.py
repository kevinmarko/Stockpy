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


# -- Wave 2 (lab_README.md, 2026-12-08 amendments; registered in code 2026-12-17) ---------------------

def _w2_read(study, p, *, alpha_metric=False, lottery=None, e_t=0.04):
    pr = {"d_t": {"p_better": 0.5, "mean_annualized": e_t, "end": "2026-10-30"}}
    if alpha_metric:
        pr["metric"] = lg.ALPHA_METRIC
        pr["alpha"] = {"p_better": p}
    else:
        pr["d_t"]["p_better"] = p
    rep = {"study": study, "labels": {"treatment": "t", "control": "equal_weight"},
           "comparison_start": "2011-01-03", "primary_read": pr}
    if lottery is not None:
        rep["guard_inputs"] = {"wave2_lottery": lottery}
    return rep


def _measured(alpha=0.06, p90=0.03, rank=0.97):
    return {"status": "measured", "measurable": True, "e_t_mean_annualized": alpha, "lottery_p90": p90,
            "percentile_rank": rank, "n_measured": 200, "n_strategies": 200}


def test_wave2_is_its_own_holm_family_of_three_and_wave1_is_unchanged():
    assert lg.WAVE2_GROUP_FILES == ("l11_net_issuance", "l12_residual_momentum", "l13_announcement_return")
    assert not set(lg.WAVE2_GROUP_FILES) & set(lg.GUARD_GROUP_FILES) and len(lg.GUARD_GROUP_FILES) == 8
    assert lg.family_of("l11_net_issuance") == "wave2" and lg.family_of("l3_quality") == "wave1"
    assert lg.family_of("l9_random_lottery") is None and lg.family_of(None) is None
    for name in lg.WAVE2_GROUP_FILES:  # registered study files exist
        assert (Path(__file__).resolve().parent.parent / "docs" / "experiments" / f"{name}.md").exists()


def test_a_wave2_read_is_judged_in_a_family_of_three_with_its_own_thresholds(tmp_path):
    cur = _w2_read("l11_net_issuance", 0.01, lottery=_measured())
    g = lg.guard_report(tmp_path, current=("l11_net_issuance", cur))
    assert g["wave"] == "wave2" and g["m"] == 3 and g["family"] == list(lg.WAVE2_GROUP_FILES)
    assert g["thresholds"] == pytest.approx([0.05 / 3, 0.05 / 2, 0.05])
    row = g["groups"]["l11_net_issuance"]
    assert row["holm"]["passes"] and row["lottery"]["passes"] and row["both_pass"]  # 0.01 <= 0.05 / 3
    assert set(g["groups"]) == set(lg.WAVE2_GROUP_FILES)


def test_unread_wave2_groups_count_as_p_one_and_never_pass(tmp_path):
    cur = _w2_read("l12_residual_momentum", 0.04, lottery=_measured())
    g = lg.guard_report(tmp_path, current=("l12_residual_momentum", cur))
    for other in ("l11_net_issuance", "l13_announcement_return"):
        assert g["groups"][other]["holm"]["read"] is False and g["groups"][other]["holm_status"] == "unavailable"
        assert not g["groups"][other]["both_pass"]
    # One read of three: its rank-1 threshold is alpha / 3, so p = 0.04 fails and p = 0.01 passes.
    assert not g["groups"]["l12_residual_momentum"]["holm"]["passes"]
    ok = lg.guard_report(tmp_path, current=("l12_residual_momentum",
                                            _w2_read("l12_residual_momentum", 0.01, lottery=_measured())))
    assert ok["groups"]["l12_residual_momentum"]["holm"]["passes"]


def test_a_read_outside_both_families_is_refused(tmp_path):
    with pytest.raises(ValueError):
        lg.guard_report(tmp_path, current=(lg.LOTTERY_FILE, _w2_read(lg.LOTTERY_FILE, 0.01)))


def test_an_alpha_metric_read_is_tested_on_its_alpha_p(tmp_path):
    rep = _w2_read("l13_announcement_return", 0.001, alpha_metric=True)
    assert lg.read_p_value(rep) == (0.001, None)
    raw = _w2_read("l13_announcement_return", 0.5)
    assert lg.read_p_value(raw) == (0.5, None)
    missing = {"primary_read": {"metric": lg.ALPHA_METRIC, "d_t": {"p_better": 0.001}}}
    p, why = lg.read_p_value(missing)
    assert p is None and why  # an alpha read with no alpha block never borrows d_t's p


def test_the_wave2_lottery_guard_is_measured_unavailable_or_failed_never_blurred(tmp_path):
    none = lg.wave2_lottery_guard(_w2_read("l11_net_issuance", 0.01))
    assert none["status"] == "unavailable" and none["measurable"] is False and none["passes"] is False
    assert "no draw yet" in none["reason"]
    good = lg.wave2_lottery_guard(_w2_read("l11_net_issuance", 0.01, lottery=_measured()))
    assert good["status"] == "measured" and good["passes"] is True and good["percentile_rank"] == 0.97
    fail = lg.wave2_lottery_guard(_w2_read("l11_net_issuance", 0.01, lottery=_measured(alpha=0.02, p90=0.03)))
    assert fail["status"] == "measured" and fail["passes"] is False
    # A block that claims it passed but is unavailable stays unavailable, with its reason.
    blk = {"status": "unavailable", "measurable": False, "e_t_mean_annualized": 0.09, "lottery_p90": 0.01,
           "reason": "unavailable: 200 random strategies' alpha (only 150 of 150 measurable)"}
    un = lg.wave2_lottery_guard(_w2_read("l11_net_issuance", 0.01, lottery=blk))
    assert un["status"] == "unavailable" and un["passes"] is False and "only 150" in un["reason"]
    # The guard needs both numbers: a measured block missing the bar is unavailable too.
    nobar = lg.wave2_lottery_guard(_w2_read("l11_net_issuance", 0.01,
                                            lottery={**_measured(), "lottery_p90": None}))
    assert nobar["status"] == "unavailable" and nobar["passes"] is False


def test_every_guard_line_says_measured_or_unavailable_and_carries_the_bounds(tmp_path):
    cur = _w2_read("l11_net_issuance", 0.01, lottery=_measured(alpha=0.06, p90=0.03, rank=0.973))
    g = lg.guard_report(tmp_path, current=("l11_net_issuance", cur))
    text = "\n".join(lg.guard_lines(g))
    assert "l11_net_issuance: Holm rank 1" in text and "PASS [measured]" in text
    assert "alpha 6.00% vs 90th pct 3.00%, rank 97th percentile of 200 draws: PASS [measured]" in text
    assert "l12_residual_momentum: Holm rank" in text and "[unavailable]" in text and "no draw yet" not in text.split("l11_net_issuance")[0]
    assert "within a family <= 5% (Holm, alpha 0.05); across the three families (L1 to L8, L11 to L13 and L14 to L16) <= 15% (union bound)" in text
    assert "1 - 0.95" not in text and "14.3" not in text and "43.1" not in text  # the corrected bounds only
    # An unavailable lottery is not printed as a failure.
    un = lg.guard_report(tmp_path, current=("l11_net_issuance", _w2_read("l11_net_issuance", 0.01)))
    line = [l for l in lg.guard_lines(un) if l.strip().startswith("l11_net_issuance")][0]
    assert "[unavailable]" in line and "fail [measured]" not in line.split("lottery:")[1]


def test_wave1_report_keeps_its_numbers_and_gains_only_additive_labels(tmp_path):
    _freeze(tmp_path, _read("l5_short_term_reversal", 0.001))
    _lottery(tmp_path, {"l5_short_term_reversal": {"start": "2010-02-01", "end": "2026-10-30",
                                                   "p90_e_t_mean_annualized": 0.01}})
    g = lg.guard_report(tmp_path)
    assert g["wave"] == "wave1" and g["m"] == 8 and g["bounds"] == lg.BOUNDS_LINE
    row = g["groups"]["l5_short_term_reversal"]
    assert row["holm_status"] == "measured" and row["lottery_status"] == "measured"
    assert g["groups"]["l1_momentum"]["holm_status"] == "unavailable"
    assert g["groups"]["l1_momentum"]["lottery_status"] == "unavailable"
    assert g["lottery_read"] == "frozen"
    assert "[measured]" in "\n".join(lg.guard_lines(g))


def test_the_runner_attaches_guards_to_a_wave2_read_but_not_to_coverage():
    assert lg.family_of("l11_net_issuance") is not None  # scripts/lab_backtest.py's condition
    import inspect

    src = inspect.getsource(bt.main)
    assert "lab_guards.family_of(report.get(\"study\")) is not None" in src
