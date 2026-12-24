"""pilots/lab_backtest_results.py: finished lab backtests on the scoreboard, and the F1/F2 rows.

Synthetic files in the shape ``scripts/lab_scheduler.py`` writes. They pin: the outcome rule, the
guard log beating the copy a read froze with, a provisional Holm "no" staying open, bad files degrading one
study only, and that no paper result reaches the board.
"""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest

from execution import lab_registry as lr
from pilots import lab_backtest_results as br
from pilots import lab_scoreboard as sb
from validation import lab_stats

G = "l3_quality"
NOW = datetime(2026, 12, 23, 15, tzinfo=timezone.utc)


def _gate(ok=True):
    return {"deployable": ok, "gate_basis": lab_stats.LAB_GATE_BASIS, "sharpe": 0.9, "dsr": 0.99, "max_drawdown": 0.2,
            "drawdown_window": -0.39, "benchmark_drawdown": -0.34}


def _guards(p, *, holm=True, lottery=True, measurable=True, final=True, group=G):
    return {"alpha": 0.05, "m": 8, "holm_final": final, "holm_label": "final" if final else "provisional (3 of 8 frozen)",
            "groups": {group: {"holm": {"p": p, "passes": holm, "read": True, "threshold": 0.00625},
                               "lottery": {"passes": lottery, "measurable": measurable, "lottery_p90": 0.05,
                                           "e_t_mean_annualized": 0.08,
                                           "reason": None if measurable else "unavailable: L9's read is not frozen yet"}}}}


def _read(p=0.003, *, guards=None, metric=None, control_ok=True, **extra):
    stat = {"p_better": p, "p_worse": 1 - p, "ci90_low_annualized": 0.02, "ci90_high_annualized": 0.08,
            "start": "2010-04-01", "end": "2026-11-27", "reason": None}
    primary = {"d_t": {**stat, "mean_annualized": 0.05}, "years": 16.6, "sharpe_treatment": 1.0, "sharpe_control": 0.9}
    if metric:
        primary.update(metric=metric, alpha={**stat, "alpha_annualized": 0.031},
                       d_t={**stat, "mean_annualized": -0.5, "p_better": 0.99})
    return {"labels": {"treatment": "quality", "control": "multifactor"}, "primary_read": primary,
            "gate": {"quality": _gate(), "multifactor": _gate(control_ok)},
            "guards": guards if guards is not None else _guards(p), "data": {"survivorship": "today's names"}, **extra}


def _save(root, group, payload):
    d = root / "lab_studies"
    d.mkdir(exist_ok=True)
    (d / f"{group}_backtest.json").write_text(payload if isinstance(payload, str) else json.dumps(payload))


def _log(root, *rows):
    d = root / "lab_studies"
    d.mkdir(exist_ok=True)
    (d / "lab_guards_log.jsonl").write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in rows) + "\n")


def _load(root, group=G):
    return br.load_backtests(root, [group])[group]


def _checks(b):
    return {c["id"]: c["passes"] for c in b["checks"]}


def test_a_pass_needs_every_check(tmp_path):
    _save(tmp_path, G, _read())
    b = _load(tmp_path)
    assert b["state"] == "frozen" and b["outcome"] == "passed"
    assert _checks(b) == {"gate_treatment": True, "gate_control": True, "beats_control": True, "holm": True, "lottery": True}
    assert (b["diff_annualized"], b["p_better"], b["treatment"], b["control"]) == (0.05, 0.003, "quality", "multifactor")
    assert b["caveat"] == "today's names" and b["gap_flattered"] is False
    _save(tmp_path, G, _read(etf_data={"survivorship": "picked in 2026; favours the idea"}))
    b = _load(tmp_path)   # L4's own, stronger note wins over the generic one
    assert b["caveat"] == "picked in 2026; favours the idea" and b["gap_flattered"] is True
    # The full-period drop beside SPY's, never the harness's smaller figure alone.
    assert "worst drop -39.0%" in b["checks"][0]["detail"] and "20.0%" not in b["checks"][0]["detail"]


@pytest.mark.parametrize("read, failed", [
    (_read(p=0.05, guards=_guards(0.05)), "beats_control"),          # the bar is strictly below 0.05
    (_read(control_ok=False), "gate_control"),
    (_read(guards=_guards(0.003, holm=False)), "holm"),
    (_read(guards=_guards(0.003, lottery=False)), "lottery"),
])
def test_one_false_check_is_not_passed(tmp_path, read, failed):
    _save(tmp_path, G, read)
    b = _load(tmp_path)
    assert b["outcome"] == "not_passed"
    assert [k for k, v in _checks(b).items() if v is False] == [failed]


def test_a_crashed_gate_run_is_no_answer_not_a_fail(tmp_path):
    read = _read()
    read["gate"]["quality"] = {"error": "harness crashed"}
    _save(tmp_path, G, read)
    b = _load(tmp_path)
    assert _checks(b)["gate_treatment"] is None and b["outcome"] == "not_measurable"


def test_l17_is_judged_on_its_own_stricter_bar(tmp_path):
    from scripts import lab_guards

    g = "l17_low_turnover_reversal"
    assert br.P_BARS == {g: lab_guards.FAMILY_ALPHA["wave4"]}
    guards = {**_guards(0.03, group=g, holm=False), "m": 1}
    _save(tmp_path, g, _read(p=0.03, guards=guards))
    b = _load(tmp_path, g)
    check = {c["id"]: c for c in b["checks"]}
    assert b["p_bar"] == pytest.approx(0.05 / 3) and check["beats_control"]["passes"] is False
    assert "0.0167" in check["beats_control"]["label"] and "1 study in the family" in check["holm"]["detail"]
    _save(tmp_path, g, _read(p=0.03, guards={"error": "x"}))
    assert _load(tmp_path, g)["outcome"] == "not_passed"


def test_unmeasured_or_provisional_guards_leave_it_pending_never_passed(tmp_path):
    _save(tmp_path, G, _read(guards=_guards(0.003, lottery=False, measurable=False)))
    b = _load(tmp_path)
    assert b["outcome"] == "pending" and _checks(b)["lottery"] is None
    _save(tmp_path, G, _read(guards=_guards(0.003, holm=False, final=False)))
    b = _load(tmp_path)
    assert b["outcome"] == "pending" and _checks(b)["holm"] is None
    _save(tmp_path, G, _read(guards={}))
    b = _load(tmp_path)
    assert b["outcome"] == "pending" and b["guards_label"] is None


def test_a_hopeless_p_is_a_final_holm_no_even_in_an_unfinished_family(tmp_path):
    _save(tmp_path, G, _read(p=0.6, guards=_guards(0.6, holm=False, final=False)))
    assert _checks(_load(tmp_path))["holm"] is False


def test_a_provisional_holm_no_can_turn_into_a_yes():
    """Why it stays open: a smaller p read later moves this one to an easier threshold."""
    before = lab_stats.holm_step_down({"a": 0.02}, ["a", "b", "c"])["groups"]["a"]
    after = lab_stats.holm_step_down({"a": 0.02, "b": 0.001}, ["a", "b", "c"])["groups"]["a"]
    assert before["passes"] is False and after["passes"] is True


def test_the_logs_last_line_beats_the_reads_own_guards(tmp_path):
    _save(tmp_path, G, _read(guards=_guards(0.003, lottery=False, measurable=False)))
    _log(tmp_path, {"at": "2026-12-01T00:00:00+00:00", "guards": _guards(0.003)}, "{torn",
         {"at": "2026-12-20T07:30:00+00:00", "trigger": "x", "guards": _guards(0.003, lottery=False)})
    b = _load(tmp_path)
    assert b["outcome"] == "not_passed" and _checks(b)["lottery"] is False
    assert b["guards_as_of"] == "2026-12-20T07:30:00+00:00" and b["guards_label"] == "final"


def test_a_later_familys_guards_are_read_from_their_own_key(tmp_path):
    g = "l14_residual_reversal"
    _save(tmp_path, g, _read(guards=_guards(0.003, group=g, holm=False, final=False)))
    _log(tmp_path, {"at": "a", "guards": _guards(0.9), "wave3_guards": _guards(0.003, group=g)})
    assert _load(tmp_path, g)["outcome"] == "passed"


def test_a_log_line_for_another_p_value_or_an_unread_group_is_ignored(tmp_path):
    _save(tmp_path, G, _read(guards=_guards(0.003)))
    unread = _guards(0.003, holm=False)
    unread["groups"][G]["holm"].update(read=False, p=1.0)
    _log(tmp_path, {"at": "a", "guards": _guards(0.4, holm=False)}, {"at": "b", "guards": unread})
    b = _load(tmp_path)
    assert b["outcome"] == "passed" and b["guards_as_of"] is None


def test_an_alpha_read_shows_alpha_not_the_raw_difference(tmp_path):
    _save(tmp_path, G, _read(metric="alpha_vs_control"))
    b = _load(tmp_path)
    assert (b["metric"], b["diff_annualized"], b["p_better"]) == ("alpha", 0.031, 0.003)


def test_l2_also_needs_its_ic_gate(tmp_path):
    g = "l2_ml_ranker"
    _save(tmp_path, g, _read(guards=_guards(0.003, group=g), ic_gate={"passes": False, "reason": "t 1.5"}))
    b = _load(tmp_path, g)
    assert b["outcome"] == "not_passed" and _checks(b)["extra_gate"] is False


def test_missing_and_broken_files_degrade_one_study_only(tmp_path):
    _save(tmp_path, G, _read())
    _save(tmp_path, "l5_short_term_reversal", "{not json")
    _save(tmp_path, "l6_low_volatility", {"primary_read": None, "gate": 3, "guards": [], "labels": None})
    out = br.load_backtests(tmp_path, [G, "l5_short_term_reversal", "l6_low_volatility", "l8_value", "l9_random_lottery"])
    assert {k: v["state"] for k, v in out.items()} == {
        G: "frozen", "l5_short_term_reversal": "unavailable", "l6_low_volatility": "frozen", "l8_value": "not_frozen",
        "l9_random_lottery": "benchmark"}
    assert out["l6_low_volatility"]["outcome"] == "not_measurable"
    assert out["l5_short_term_reversal"]["reason"] == "the saved result is unreadable"
    assert out["l8_value"]["diff_annualized"] is None and "not been read" in out["l8_value"]["reason"]
    assert out["l9_random_lottery"]["outcome"] is None
    json.dumps(out, allow_nan=False)


def test_non_finite_numbers_become_null_and_never_pass(tmp_path):
    _save(tmp_path, G, json.dumps(_read(p=float("nan"), guards=_guards(float("nan")))))
    b = _load(tmp_path)
    assert b["p_better"] is None and _checks(b)["beats_control"] is None and _checks(b)["holm"] is None
    assert b["outcome"] == "not_measurable"


def test_no_server_path_reaches_the_payload(tmp_path):
    (tmp_path / "lab_studies" / f"{G}_backtest.json").mkdir(parents=True)
    b = _load(tmp_path)
    assert b["state"] == "unavailable" and str(tmp_path) not in json.dumps(b)


@pytest.mark.parametrize("report", [
    {"stop": {"triggered": True, "reasons": ["only 8 years"]}},
    {"stop_rule": {"stop": True, "reasons": ["only 8 years"]}},      # L11's shape
])
def test_a_final_stop_closes_the_study_and_names_why(tmp_path, report):
    (tmp_path / "lab_studies").mkdir()
    (tmp_path / "lab_studies" / "l11_net_issuance_coverage.json").write_text(json.dumps({"report": report}))
    b = _load(tmp_path, "l11_net_issuance")
    assert b["state"] == "closed" and "STOP" in b["reason"] and "only 8 years" in b["reason"]


@pytest.mark.parametrize("released", [False, True])
@pytest.mark.parametrize("where", ["top", "universe"])
def test_a_stop_on_a_short_universe_is_final_only_once_released(tmp_path, released, where):
    from scripts import lab_guards

    g, d = "l16_dividend_month", tmp_path / "lab_studies"
    d.mkdir()
    report = {"stop": {"triggered": True, "reasons": ["few names"]}}
    rec = {"report": report, "short_rebalances": 3} if where == "top" else {
        "report": {**report, "universe": {"short_rebalances": 3}}}
    (d / f"{g}_coverage.json").write_text(json.dumps(rec))
    if released:
        (d / lab_guards.RELEASES_FILE).write_text(json.dumps({"l16": {}}))
    b = _load(tmp_path, g)
    assert b["state"] == ("closed" if released else "not_frozen")
    assert (lab_guards.coverage_stop(tmp_path, g) is not None) is released
    assert released or "not final" in b["reason"]


def test_l10_is_closed_not_waiting(tmp_path):
    b = _load(tmp_path, "l10_insider")
    assert b["state"] == "closed" and "2026-12-02" in b["reason"] and b["outcome"] is None


# ---------------------------------------------------------------------------
# F1, F2 and the board
# ---------------------------------------------------------------------------
def test_forecast_studies_never_open_their_saved_result(tmp_path):
    assert [r["frozen"] for r in br.load_forecast_studies(tmp_path)] == [False, False]
    (tmp_path / "lab_studies").mkdir()
    (tmp_path / "lab_studies" / "f1_volatility_replay.json").write_text('{"secret": 98765.4')   # not even valid JSON
    out = br.load_forecast_studies(tmp_path)
    assert [(r["id"], r["frozen"]) for r in out] == [("F1", True), ("F2", False)] and "98765" not in json.dumps(out)


def test_forecast_read_dates_match_the_study_files():
    from pathlib import Path

    root = Path(__file__).resolve().parents[1]
    for spec in br.FORECAST_STUDIES:
        assert spec["read_on"] in (root / "docs/experiments" / f"{spec['doc']}.md").read_text(encoding="utf-8")


def _sections(payloads, errors=None, now=NOW):
    b = sb.build_scoreboard(payloads, errors or {}, now, switch_reader=lambda name: True)
    return {s["kind"]: s for s in b["sections"]}, b


def test_board_carries_the_block_and_still_no_paper_result(tmp_path):
    _save(tmp_path, G, _read())
    secs, board = _sections({"lab_backtests": br.load_backtests(tmp_path, [s.group for s in lr.LAB_STUDIES]),
                             "forecast_studies": br.load_forecast_studies(tmp_path)})
    rows = {r["id"]: r for r in secs["lab"]["rows"]}
    assert rows["L3"]["backtest"]["outcome"] == "passed"
    assert rows["L3"]["verdict"] is None and rows["L3"]["realized_pnl"] is None
    assert "withheld" not in rows["L14"]["realized_pnl_reason"]
    assert rows["lab/control/random"]["backtest"] is None
    other = {r["id"]: r for r in secs["standalone_study"]["rows"]}
    assert list(other) == ["O1", "A1", "F1", "F2"]
    assert other["F1"]["status"] == "not_started" and other["F1"]["readable_on"]["date"] == "2027-01-15"
    assert all(r["realized_pnl"] is None and r["verdict"] is None and r["backtest"] is None for r in other.values())
    json.dumps(board, allow_nan=False)


def test_board_says_when_the_results_could_not_be_loaded():
    secs, board = _sections({}, {"lab_backtests": "OSError: gone", "forecast_studies": "OSError: gone"})
    assert all(r["backtest"]["state"] == "unavailable" and "gone" in r["backtest"]["reason"]
               for r in secs["lab"]["rows"] if r["group"] == "studies")
    assert [r["id"] for r in secs["standalone_study"]["rows"]] == ["O1", "A1"]
    assert "gone" in secs["standalone_study"]["reason"]
    assert board["sources"]["lab_backtests"]["ok"] is False


def test_forecast_status_after_the_read_date(tmp_path):
    later = datetime(2027, 2, 1, 15, tzinfo=timezone.utc)

    def f1():
        secs, _ = _sections({"forecast_studies": br.load_forecast_studies(tmp_path)}, now=later)
        return next(r for r in secs["standalone_study"]["rows"] if r["id"] == "F1")

    assert f1()["status"] == "ready" and f1()["readable_on"]["date"] is None
    assert "2027-01-15" in f1()["readable_on"]["reason"]
    (tmp_path / "lab_studies").mkdir()
    (tmp_path / "lab_studies" / "f1_volatility_replay.json").write_text("{}")
    assert f1()["status"] == "decided"
