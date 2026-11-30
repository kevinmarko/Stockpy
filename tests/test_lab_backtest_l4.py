"""Runner tests for paper lab L4 (scripts/lab_backtest.py --study l4): ETF
trend vs 60/40, operator OK 2026-11-30. No network: the fake fetcher, fake
harness and read-only temp database of tests/test_lab_backtest.py."""
from __future__ import annotations

import json
from datetime import date, datetime, timezone

import pandas as pd
import pytest

from execution import lab_eligibility as le
from scripts import lab_backtest as bt
from scripts import lab_guards
from validation import lab_etf_trend as et
from validation.lab_stats import LAB_GATE_BASIS
from tests.test_lab_backtest import FakeHarness, _sha, env  # noqa: F401  (env is a fixture)


def _argv(env, *extra):  # noqa: F811
    return ["--study", "l4", "--start", "2015-01-01", "--end", "2018-06-30", "--db", str(env["db"]),
            "--exclude-file", str(env["exclude"]), "--output-dir", str(env["out"]), "--n-draws", "300", *extra]


def _weekdays(d):
    """Weekdays minus 2027-01-01 (the holiday calendar of tests/test_lab_eligibility.py)."""
    return d.weekday() < 5 and d != date(2027, 1, 1)


def _etf_calls(fetch):
    return [c for c in fetch.calls if set(c[0]) == set(et.L4_ETFS)]


def test_l4_is_registered_in_the_runner_beside_the_others():
    assert "l4" in bt.STUDIES and bt.STUDY_FILES["l4"] == "l4_etf_trend"
    assert "l4" in bt.COVERAGE_STUDIES and "l4" not in bt.COVERAGE_ONLY_STUDIES
    assert bt.DEFAULT_STARTS["l4"] == "2005-01-01"
    assert "l4_etf_trend" in lab_guards.GUARD_GROUP_FILES          # Holm's m = 8 family, unchanged
    assert len(lab_guards.GUARD_GROUP_FILES) == 8


def test_coverage_only_prints_the_etfs_and_computes_no_return(env, capsys, monkeypatch):  # noqa: F811
    from validation import lab_books

    def no_returns(*a, **k):
        raise AssertionError("--coverage-only must not simulate a book")

    monkeypatch.setattr(lab_books, "simulate_book", no_returns)
    monkeypatch.setattr(et, "simulate_book", no_returns)
    before = _sha(env["db"])
    code = bt.main(_argv(env, "--coverage-only"), fetch=env["fetch"], harness_cls=FakeHarness)
    out = capsys.readouterr().out
    assert "ETF coverage (no returns computed)" in out
    assert "First month-end with all ten complete:" in out and "BIL: " in out
    assert "Primary" not in out and "Gate" not in out and not FakeHarness.instances
    assert code == 0                                   # all ten complete, no gap
    assert _sha(env["db"]) == before
    assert not (env["out"] / "lab_studies").exists()


def test_the_etfs_are_fetched_on_their_own_and_the_stock_bars_are_unchanged(env):  # noqa: F811
    bt.main(_argv(env, "--no-gate"), fetch=env["fetch"])
    etf = _etf_calls(env["fetch"])
    assert {c[1] for c in etf} == {bt.RETURNS_VARIANT, bt.UNIVERSE_VARIANT}
    assert all(c[0] == et.L4_BAR_SYMBOLS for c in etf)
    stock = [c for c in env["fetch"].calls if c not in etf]
    assert stock and all("QQQ" not in c[0] and "SPY" in c[0] for c in stock)   # as for L1


def test_read_gate_and_guard_input(env, capsys):  # noqa: F811
    code = bt.main(_argv(env, "--json", "--guard-window-start", "2015-03-02"), fetch=env["fetch"],
                   harness_cls=FakeHarness)
    rep = json.loads(capsys.readouterr().out)
    assert code == 0
    assert rep["study"] == "l4_etf_trend"
    assert rep["labels"] == {"treatment": "trend", "control": "sixty_forty"}
    assert rep["control_sleeve_id"] == "lab/l4_etf_trend/sixty_forty"
    d = rep["primary_read"]["d_t"]
    assert d["n"] > 0 and d["start"] >= rep["comparison_start"] and d["p_better"] is not None
    # The gate: both arms, the lab's basis; no random control (L4 trades its own ETFs).
    assert set(rep["gate"]) == {"trend", "sixty_forty"}
    for g in rep["gate"].values():
        assert g["gate_basis"] == LAB_GATE_BASIS and g["deployable"] is True and g["pbo"] is None
    assert sorted(h.run_args["name"] for h in FakeHarness.instances) == ["lab_l4_sixty_forty", "lab_l4_trend"]
    for h in FakeHarness.instances:
        assert h.kwargs["record_to_history_db"] is False
        assert str(h.run_args["X"].index[0].date()) >= rep["comparison_start"]
    assert set(rep["arms"]) == {"trend", "sixty_forty"}
    assert rep["arms"]["trend"]["max_drawdown"] is not None
    # Guard B's input: e_t against the stock universe's equal-weight book, on L9's window.
    gi = rep["guard_inputs"]["e_t_vs_equal_weight"]
    assert gi["control_sleeve_id"] == "lab/control/equal_weight"
    assert gi["window_start"] == max(rep["comparison_start"], "2015-03-02") and gi["d_t"]["n"] > 0
    assert lab_guards.group_e_t(rep)[0] == pytest.approx(gi["d_t"]["mean_annualized"])
    # Guard A sees this read as L4's p.
    assert rep["guards"]["groups"]["l4_etf_trend"]["holm"]["p"] == pytest.approx(d["p_better"])
    ex = rep["exploratory"]
    assert {"gross_d_t", "spy_worst_months", "trend_vs_equal_weight_rho"} <= set(ex)
    assert ex["spy_worst_months"]["k"] >= 1
    assert rep["universe"]["rule"]["size"] == 10 and rep["universe"]["short_rebalances"] == 0
    assert "hindsight" in rep["etf_data"]["survivorship"]
    assert rep["start_signal_day"] < rep["comparison_start"]


def test_text_read_names_the_arms(env, capsys):  # noqa: F811
    bt.main(_argv(env, "--no-gate"), fetch=env["fetch"])
    out = capsys.readouterr().out
    assert "Primary d_t (trend - sixty_forty)" in out and "Sharpe sixty_forty" in out


def test_a_frozen_l4_read_is_decided_by_the_eligibility_step(env, capsys):  # noqa: F811
    argv = [a for a in _argv(env, "--freeze") if a not in ("--n-draws", "300")]
    assert bt.main(argv, fetch=env["fetch"], harness_cls=FakeHarness) == 0
    path = env["out"] / "lab_studies" / "l4_etf_trend_backtest.json"
    assert json.loads(path.read_text())["labels"]["treatment"] == "trend"
    with open(env["out"] / "lab_studies" / "lab_guards_log.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": "2026-12-02T07:30:00+00:00", "trigger": "l4_etf_trend frozen"}) + "\n")
    events = le.decide_all(env["out"], pinned_end=date(2026, 12, 31),
                           now_utc=datetime(2027, 1, 1, 7, 30, tzinfo=timezone.utc),
                           paper_start=date(2027, 1, 4), is_trading_day=_weekdays)
    rec = json.loads(le.group_path(env["out"], "l4_etf_trend").read_text())
    assert rec["trades"] is True and rec["start"] == "2027-01-04"
    assert rec["sleeves"] == {"sixty_forty": "lab/l4_etf_trend/sixty_forty", "trend": "lab/l4_etf_trend/trend"}
    assert rec["primary_control"] == "lab/l4_etf_trend/sixty_forty"
    assert any(e.kind == "decided" and e.subject == "l4_etf_trend" for e in events)
    trading = le.trading_sleeves(env["out"])
    assert set(trading) == {"lab/l4_etf_trend/sixty_forty", "lab/l4_etf_trend/trend"}
    # An ETF group's decision never decides the stock groups' random control.
    assert not (le.eligibility_dir(env["out"]) / le.RANDOM_FILE).exists()


def test_a_failing_arm_keeps_the_group_off_paper(env, capsys):  # noqa: F811
    class FailTrend(FakeHarness):
        def run(self, start_date, end_date, X, y, strategy_name, **kw):
            rep = super().run(start_date, end_date, X, y, strategy_name, **kw)
            if strategy_name.endswith("_trend"):
                rep.to_summary_dict = lambda: {"deployable": False, "sharpe": 0.2, "dsr": 0.4, "max_drawdown": 0.1}
            return rep

    argv = [a for a in _argv(env, "--freeze") if a not in ("--n-draws", "300")]
    assert bt.main(argv, fetch=env["fetch"], harness_cls=FailTrend) == 2       # a gate problem
    with open(env["out"] / "lab_studies" / "lab_guards_log.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": "2026-12-02T07:30:00+00:00", "trigger": "l4_etf_trend frozen"}) + "\n")
    le.decide_all(env["out"], pinned_end=date(2026, 12, 31), now_utc=datetime(2027, 1, 1, 7, 30, tzinfo=timezone.utc),
                  paper_start=date(2027, 1, 4), is_trading_day=_weekdays)
    rec = json.loads(le.group_path(env["out"], "l4_etf_trend").read_text())
    assert rec["trades"] is False and "trend" in rec["reason"]
    assert le.trading_sleeves(env["out"]) == {}


def test_an_etf_without_bars_never_starts_and_is_held(env, capsys):  # noqa: F811
    fetch = env["fetch"]

    def no_dbc(tickers, start, end, variant):
        out = fetch(tickers, start, end, variant)
        out.pop("DBC", None)
        return out

    code = bt.main(_argv(env, "--coverage-only", "--json"), fetch=no_dbc)
    rep = json.loads(capsys.readouterr().out)
    assert code == 2                                       # short: the scheduler holds the read
    assert rep["etf_coverage"]["start_signal_day"] is None
    assert rep["universe"]["etfs_without_bars"] == ["DBC"] and rep["universe"]["short_rebalances"] == 1


def test_etf_and_stock_bars_must_end_on_the_same_day():
    with pytest.raises(RuntimeError, match="same --end"):
        bt.run_l4({"end": "2018-06-30"}, {"end": "2018-06-29", "adj_close": pd.DataFrame(
            {"SPY": [1.0, 1.1]}, index=pd.bdate_range("2018-06-28", periods=2)),
            "raw_close": pd.DataFrame()}, None)
