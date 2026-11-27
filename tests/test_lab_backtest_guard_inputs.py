"""Guard B's inputs in scripts/lab_backtest.py (lab scheduler PR, 2026-11-27):
L9's common start from its coverage pass, each group read's e_t against
lab/control/equal_weight on L9's window, and the --lottery-window-for and
--guard-window-start flags. No network: the fixtures of tests/test_lab_backtest.py."""
from __future__ import annotations

import json

import pandas as pd

from scripts import lab_backtest as bt
from tests.test_lab_backtest import FakeHarness, env  # noqa: F401  (env is a fixture)
from validation import lab_lottery, lab_price_books


def _argv(env, study, *extra):  # noqa: F811
    return ["--study", study, "--start", "2015-01-01", "--end", "2018-06-30", "--db", str(env["db"]),
            "--exclude-file", str(env["exclude"]), "--output-dir", str(env["out"]), "--n-draws", "300", *extra]


def _json(capsys):
    return json.loads(capsys.readouterr().out)


def test_l9_coverage_common_start_is_the_one_its_books_give(env, capsys):  # noqa: F811
    bt.main(_argv(env, "l9", "--coverage-only", "--json"), fetch=env["fetch"])
    cov = _json(capsys)
    assert cov["common_start"]
    bt.main(_argv(env, "l9", "--json", "--no-gate"), fetch=env["fetch"])
    assert _json(capsys)["comparison_start"] == cov["common_start"]


def test_lottery_common_start_needs_every_schedule():
    cal = pd.bdate_range("2020-01-01", periods=10)
    a = {cal[2]: {"X": 1.0}}
    b = {cal[4]: {"Y": 1.0}, cal[6]: {"Y": 1.0}}
    assert bt.lottery_common_start(cal, [a, b]) == str(cal[5].date())
    assert bt.lottery_common_start(cal, [a, {}]) is None
    assert bt.lottery_common_start(cal, [{cal[-1]: {"X": 1.0}}]) is None   # no session after it


def test_price_study_reads_carry_e_t_on_the_guard_window(env, capsys):  # noqa: F811
    bt.main(_argv(env, "l5", "--json", "--no-gate"), fetch=env["fetch"])
    base = _json(capsys)
    gi = base["guard_inputs"]["e_t_vs_equal_weight"]
    # Without a guard start, the window is the read's own and e_t is its d_t.
    assert gi["window_start"] == base["comparison_start"] and gi["l9_common_start"] is None
    assert gi["d_t"]["mean_annualized"] == base["primary_read"]["d_t"]["mean_annualized"]
    later = str((pd.Timestamp(base["comparison_start"]) + pd.Timedelta(days=200)).date())
    bt.main(_argv(env, "l5", "--json", "--no-gate", "--guard-window-start", later), fetch=env["fetch"])
    rep = _json(capsys)
    gi = rep["guard_inputs"]["e_t_vs_equal_weight"]
    assert gi["window_start"] == later and gi["l9_common_start"] == later
    assert gi["d_t"]["n"] < base["primary_read"]["d_t"]["n"]
    assert rep["primary_read"] == base["primary_read"]         # the decision's read is untouched


def test_l1_read_carries_e_t_against_equal_weight(env, capsys):  # noqa: F811
    bt.main(_argv(env, "l1", "--json", "--no-gate"), fetch=env["fetch"])
    rep = _json(capsys)
    gi = rep["guard_inputs"]["e_t_vs_equal_weight"]
    assert gi["control_sleeve_id"] == lab_price_books.EQUAL_WEIGHT_SLEEVE_ID
    assert gi["window_start"] == rep["comparison_start"]
    assert gi["equal_weight_first_fill"] < gi["window_start"]
    assert gi["d_t"]["mean_annualized"] is not None
    assert rep["labels"]["control"] == "raw"                     # L1's own rule is unchanged


def test_guard_input_unavailable_when_equal_weight_is_not_invested_first():
    cal = pd.bdate_range("2020-01-01", periods=30)
    r = pd.Series(0.001, index=cal)
    trt = type("B", (), {"returns": r, "start": cal[5]})()
    ew = type("B", (), {"returns": r, "start": cal[10]})()
    out = bt.equal_weight_guard_input(trt, ew, cal[8], None, n_draws=200)
    assert out["reason"].startswith("unavailable") and "d_t" not in out
    out = bt.equal_weight_guard_input(trt, ew, cal[8], cal[12], n_draws=200)
    assert out["window_start"] == str(cal[12].date()) and out["d_t"]["n"] > 0


def test_flag_rules(env, capsys):  # noqa: F811
    assert bt.main(_argv(env, "l5", "--lottery-window-for", "l5_short_term_reversal"), fetch=env["fetch"]) == 1
    assert bt.main(_argv(env, "l9", "--lottery-window-for", "nope"), fetch=env["fetch"]) == 1
    assert bt.main(_argv(env, "l9", "--freeze", "--lottery-window-for", "l5_short_term_reversal"),
                   fetch=env["fetch"]) == 1
    assert bt.main(_argv(env, "l9", "--guard-window-start", "2016-01-04"), fetch=env["fetch"]) == 1
    assert bt.main(_argv(env, "l5", "--coverage-only", "--guard-window-start", "2016-01-04"),
                   fetch=env["fetch"]) == 1
    # A group with no frozen read has no window yet.
    assert bt.main(_argv(env, "l9", "--lottery-window-for", "l5_short_term_reversal"), fetch=env["fetch"]) == 1
    assert "has no frozen read" in capsys.readouterr().err


def test_lottery_window_for_computes_only_that_groups_window(env, capsys):  # noqa: F811
    for name, start in (("l5_short_term_reversal", "2016-03-01"), ("l6_low_volatility", "2016-06-01")):
        path = env["out"] / "lab_studies" / f"{name}_backtest.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"comparison_start": start, "primary_read": {"d_t": {"end": "2018-06-29"}}}))
    FakeHarness.instances = []
    bt.main(_argv(env, "l9", "--json", "--lottery-window-for", "l6_low_volatility"),
            fetch=env["fetch"], harness_cls=FakeHarness)
    rep = _json(capsys)
    assert set(rep["windows"]) == {"l6_low_volatility"}        # no full or 2015+ window
    assert not FakeHarness.instances and "lottery_gate" not in rep   # guard B needs no gate
    # Batch review #9: the bars stop before the group's end (2018-06-29), so the
    # window reports the day it really ends on, and guard B's end check sees it.
    w = rep["windows"]["l6_low_volatility"]
    last_bar = str(env["fetch"].cal[-1].date())
    assert w["requested_end"] == "2018-06-29" and w["end"] == last_bar < "2018-06-29"
    assert not (env["out"] / "lab_studies" / "l9_random_lottery_backtest.json").exists()
    assert lab_lottery.SEED == rep["seed"]
