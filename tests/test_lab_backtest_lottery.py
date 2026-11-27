"""Runner tests for paper lab L9, the random-strategy lottery
(scripts/lab_backtest.py --study l9). No network: the fake fetcher, fake
harness and read-only temp database from tests/test_lab_backtest.py."""
from __future__ import annotations

import json

from scripts import lab_backtest as bt
from tests.test_lab_backtest import FakeHarness, _sha, env  # noqa: F401  (env is a fixture)
from validation import lab_lottery as ll


def _argv(env, *extra):  # noqa: F811
    return ["--study", "l9", "--start", "2015-01-01", "--end", "2018-06-30", "--db", str(env["db"]),
            "--exclude-file", str(env["exclude"]), "--output-dir", str(env["out"]), "--n-draws", "300", *extra]


def test_l9_is_registered_in_the_runner():
    assert "l9" in bt.STUDIES and "l9" in bt.COVERAGE_STUDIES
    assert bt.STUDY_FILES["l9"] == "l9_random_lottery"
    assert bt.DEFAULT_STARTS["l9"] == "2005-01-01"
    assert "l9" not in bt.PRICE_STUDIES  # never a paper arm: no treatment-vs-control arm pair


def test_coverage_only_prints_membership_and_computes_no_return(env, capsys, monkeypatch):  # noqa: F811
    from validation import lab_books

    def no_returns(*a, **k):
        raise AssertionError("--coverage-only must not simulate a book")

    monkeypatch.setattr(lab_books, "simulate_book", no_returns)
    monkeypatch.setattr("validation.lab_lottery.simulate_book", no_returns)
    monkeypatch.setattr("validation.lab_price_books.simulate_book", no_returns)
    before = _sha(env["db"])
    code = bt.main(_argv(env, "--coverage-only"), fetch=env["fetch"], harness_cls=FakeHarness)
    out = capsys.readouterr().out
    assert "membership and turnover (no returns computed)" in out
    for s in ll.draw_strategies():
        assert f"{s.id} {s.factor} L={s.lookback}" in out
    assert "equal_weight: " in out
    assert "e_t" not in out and "Gate" not in out and not FakeHarness.instances
    assert code == 2  # 30 names is short of the 500-name universe
    assert _sha(env["db"]) == before
    assert not (env["out"] / "lab_studies").exists()


def test_coverage_only_json_has_every_strategy_and_no_returns(env, capsys):  # noqa: F811
    bt.main(_argv(env, "--coverage-only", "--json"), fetch=env["fetch"])
    rep = json.loads(capsys.readouterr().out)
    assert rep["coverage_only"] is True
    assert [s["id"] for s in rep["strategies"]] == [f"R{i:02d}" for i in range(1, 21)]
    assert set(rep["membership"]) == {f"R{i:02d}" for i in range(1, 21)} | {"equal_weight"}
    assert "windows" not in rep and "arms" not in rep and "lottery_gate" not in rep
    r13 = rep["membership"]["R13"]  # L = 252: its first signal waits for 253 sessions
    assert r13["fills"] > 0 and r13["first_signal_day"] > rep["membership"]["R08"]["first_signal_day"]


def test_read_reports_the_distribution_and_gates_every_strategy(env, capsys):  # noqa: F811
    code = bt.main(_argv(env, "--json"), fetch=env["fetch"], harness_cls=FakeHarness)
    rep = json.loads(capsys.readouterr().out)
    assert code == 2  # the short synthetic universe, not the gate
    assert rep["study"] == "l9_random_lottery"
    assert rep["benchmark_only"].startswith("L9 is never adopted")
    assert rep["seed"] == 2026112509
    assert rep["control_sleeve_id"] == "lab/control/equal_weight"
    assert [(s["id"], s["factor"]) for s in rep["strategies"]] == [(s.id, s.factor) for s in ll.draw_strategies()]
    ids = {f"R{i:02d}" for i in range(1, 21)}
    # Every strategy is gated in every window: the full one and 2015 on.
    assert set(rep["lottery_gate"]) == ids and len(FakeHarness.instances) == 40
    names = sorted(h.run_args["name"] for h in FakeHarness.instances)
    assert "lab_l9_R01" in names and "lab_l9_R01_from2015" in names
    assert "gate" not in rep  # a random rule failing the gate is the expected result, not an exit-2 problem
    assert set(rep["arms"]) == ids | {"equal_weight"}
    assert set(rep["windows"]) == {"full", "2015+"}
    full = rep["windows"]["full"]
    assert full["start"] == rep["comparison_start"]
    assert set(full["strategies"]) == ids
    assert full["gate"]["passed"] == 20  # FakeHarness says deployable
    assert isinstance(full["p90_e_t_mean_annualized"], float)
    assert full["statistics"]["e_t_mean_annualized"]["n"] == 20
    assert rep["windows"]["2015+"]["gate"]["passed"] == 20
    # The full window starts at the latest first fill (an L = 252 strategy or later).
    assert rep["comparison_start"] == max(rep["first_fills"].values())


def test_frozen_group_windows_are_read_for_their_dates_only(env, capsys):  # noqa: F811
    studies = env["out"] / "lab_studies"
    studies.mkdir(parents=True)
    (studies / "l1_momentum_backtest.json").write_text(json.dumps({
        "comparison_start": "2017-01-03", "primary_read": {"d_t": {"end": "2018-01-31", "mean_annualized": 0.5}},
    }), encoding="utf-8")
    (studies / "l3_quality_backtest.json").write_text("not json", encoding="utf-8")
    bt.main(_argv(env, "--json", "--no-gate"), fetch=env["fetch"])
    rep = json.loads(capsys.readouterr().out)
    w = rep["windows"]["l1_momentum"]
    assert w["start"] == "2017-01-03" and w["end"] == "2018-01-31"
    assert all("2017-01-03" <= r["start"] and r["end"] <= "2018-01-31"
               for r in w["strategies"].values() if r["days"])
    assert [s["group"] for s in rep["group_windows_skipped"]] == ["l3_quality"]
    assert "lottery_gate" not in rep and w["gate"] is None


def test_a_group_window_is_gated_on_its_own_days(env, capsys):  # noqa: F811
    studies = env["out"] / "lab_studies"
    studies.mkdir(parents=True)
    (studies / "l5_short_term_reversal_backtest.json").write_text(json.dumps({
        "comparison_start": "2017-01-03", "primary_read": {"d_t": {"end": "2018-01-31"}},
    }), encoding="utf-8")
    bt.main(_argv(env, "--json"), fetch=env["fetch"], harness_cls=FakeHarness)
    rep = json.loads(capsys.readouterr().out)
    assert rep["windows"]["l5_short_term_reversal"]["gate"]["passed"] == 20
    runs = [h.run_args for h in FakeHarness.instances if h.run_args["name"].endswith("_l5_short_term_reversal")]
    assert len(runs) == 20
    assert all(r["start_date"] >= "2017-01-03" and r["end_date"] <= "2018-01-31" for r in runs)


def test_text_read_names_the_benchmark_and_the_90th_percentile(env, capsys):  # noqa: F811
    bt.main(_argv(env, "--no-gate"), fetch=env["fetch"])
    out = capsys.readouterr().out
    assert "the luck benchmark (never adopted, never a sleeve)" in out
    assert "90th percentile" in out and "full (" in out and "2015+ (" in out
    assert "adopt" not in out.replace("never adopted", "")


def test_freeze_names_the_study_file(env, capsys):  # noqa: F811
    argv = [a for a in _argv(env, "--no-gate", "--freeze") if a not in ("--n-draws", "300")]
    bt.main(argv, fetch=env["fetch"])
    path = env["out"] / "lab_studies" / "l9_random_lottery_backtest.json"
    assert path.exists()
    assert json.loads(path.read_text())["study"] == "l9_random_lottery"
    assert bt.main(_argv(env, "--coverage-only", "--freeze"), fetch=env["fetch"]) == 1
