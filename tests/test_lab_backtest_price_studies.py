"""Runner tests for the price-only lab studies, L5 and L6
(scripts/lab_backtest.py --study l5 / l6). No network: the fake fetcher,
fake harness and read-only temp database from tests/test_lab_backtest.py."""
from __future__ import annotations

import json

import pytest

from scripts import lab_backtest as bt
from tests.test_lab_backtest import FakeHarness, _sha, env  # noqa: F401  (env is a fixture)


def _argv(env, study, *extra):  # noqa: F811
    return ["--study", study, "--start", "2015-01-01", "--end", "2018-06-30", "--db", str(env["db"]),
            "--exclude-file", str(env["exclude"]), "--output-dir", str(env["out"]), "--n-draws", "300", *extra]


@pytest.mark.parametrize("study,trt", [("l5", "losers"), ("l6", "low_vol")])
def test_coverage_only_prints_membership_and_computes_no_return(env, capsys, monkeypatch, study, trt):  # noqa: F811
    from validation import lab_books

    def no_returns(*a, **k):
        raise AssertionError("--coverage-only must not simulate a book")

    monkeypatch.setattr(lab_books, "simulate_book", no_returns)
    monkeypatch.setattr("validation.lab_price_books.simulate_book", no_returns)
    before = _sha(env["db"])
    code = bt.main(_argv(env, study, "--coverage-only"), fetch=env["fetch"], harness_cls=FakeHarness)
    out = capsys.readouterr().out
    assert "membership and turnover (no returns computed)" in out
    assert f"{trt}: " in out and "equal_weight: " in out
    assert "Primary" not in out and "Gate" not in out and not FakeHarness.instances
    assert code == 2  # 30 names is short of the 500-name universe
    assert _sha(env["db"]) == before
    assert not (env["out"] / "lab_studies").exists()


@pytest.mark.parametrize("study,trt", [("l5", "losers"), ("l6", "low_vol")])
def test_read_and_gate_against_the_shared_equal_weight_control(env, capsys, study, trt):  # noqa: F811
    code = bt.main(_argv(env, study, "--json"), fetch=env["fetch"], harness_cls=FakeHarness)
    rep = json.loads(capsys.readouterr().out)
    assert code == 2
    assert rep["study"] == bt.STUDY_FILES[study]
    assert rep["labels"] == {"treatment": trt, "control": "equal_weight"}
    assert rep["control_sleeve_id"] == "lab/control/equal_weight"
    assert rep["primary_read"]["d_t"]["n"] > 0
    assert rep["primary_read"]["d_t"]["start"] >= rep["comparison_start"]
    assert set(rep["gate"]) == {trt, "equal_weight", "control"}
    assert set(rep["arms"]) == {trt, "equal_weight", "control"}
    assert {f"{trt}_vs_control", "gross_d_t"} <= set(rep["exploratory"])
    assert rep["membership"][trt]["fills"] > 0
    if study == "l5":
        assert rep["exploratory"]["earnings_week_cut"].startswith("not computed")
        # Weekly whole-book replacement trades far more often than the monthly control.
        assert rep["arms"]["losers"]["fills"] > 3 * rep["arms"]["equal_weight"]["fills"]
    else:
        assert rep["exploratory"]["beta_alpha_vs_equal_weight"]["beta"] is not None
        assert rep["exploratory"]["overlap_with_l3_multifactor"].startswith("not computed")


def test_text_read_names_the_arms(env, capsys):  # noqa: F811
    bt.main(_argv(env, "l6", "--no-gate"), fetch=env["fetch"])
    out = capsys.readouterr().out
    assert "Primary d_t (low_vol - equal_weight)" in out
    assert "Sharpe equal_weight" in out


def test_freeze_names_the_study_file(env, capsys):  # noqa: F811
    argv = [a for a in _argv(env, "l5", "--no-gate", "--freeze") if a not in ("--n-draws", "300")]
    assert bt.main(_argv(env, "l5", "--no-gate", "--freeze"), fetch=env["fetch"]) == 1  # 300 draws refused
    bt.main(argv, fetch=env["fetch"])
    path = env["out"] / "lab_studies" / "l5_short_term_reversal_backtest.json"
    assert path.exists()
    assert json.loads(path.read_text())["labels"]["treatment"] == "losers"


def test_coverage_only_flag_rules(env, capsys):  # noqa: F811
    assert bt.main(_argv(env, "l5", "--coverage-only", "--freeze"), fetch=env["fetch"]) == 1
    assert bt.main(_argv(env, "l1", "--coverage-only"), fetch=env["fetch"]) == 1
    err = capsys.readouterr().err
    assert "--coverage-only is for --study" in err and "l5" in err and "l6" in err


def test_run_price_study_refuses_other_studies(env):  # noqa: F811
    with pytest.raises(ValueError):
        bt.run_price_study("l1", {}, {}, None)


def test_coverage_turnover_skips_the_volatility_warm_up(env, capsys):  # noqa: F811
    """Batch review #7: L6's empty warm-up fills are not counted as names held."""
    bt.main(_argv(env, "l6", "--coverage-only", "--json"), fetch=env["fetch"])
    rep = json.loads(capsys.readouterr().out)
    m = rep["membership"]["low_vol"]
    assert m["min_names_held"] is not None and m["min_names_held"] > 0
