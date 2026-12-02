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
    # The equal-weight e_t is still carried, for L9's benchmark window only.
    gi = rep["guard_inputs"]["e_t_vs_equal_weight"]
    assert gi["control_sleeve_id"] == "lab/control/equal_weight"
    assert gi["window_start"] == max(rep["comparison_start"], "2015-03-02") and gi["d_t"]["n"] > 0
    # Guard B for L4 (decision 1, second 2026-11-30 note): 20 random in/out rules
    # against the same risk-matched control as d_t, L9's bar.
    rr = rep["guard_inputs"]["random_etf_rules"]
    assert rr["n_rules"] == 20 and len(rr["rules_e_t_mean_annualized"]) == 20 and len(rr["seeds"]) == 20
    assert rr["e_t_mean_annualized"] == pytest.approx(d["mean_annualized"])
    assert rr["window_start"] == rep["comparison_start"]
    gb = rep["guards"]["groups"]["l4_etf_trend"]["lottery"]
    assert gb["basis"] == rr["basis"] and gb["e_t_mean_annualized"] == pytest.approx(rr["e_t_mean_annualized"])
    assert gb["lottery_p90"] == pytest.approx(rr["lottery_p90"]) and gb["passes"] == rr["passes"]
    # Decision 2: the primary is against the risk-matched control; the unscaled
    # 60/40 is a disclosed secondary.
    assert "diluted with BIL" in rep["primary"]
    sec = rep["secondary_read_raw_sixty_forty"]
    assert "decides nothing" in sec["note"] and sec["d_t"]["n"] == d["n"]
    rm = rep["control_risk_match"]
    assert rm["months"] > 0 and 0 < rm["min_scale"] <= rm["mean_scale"] <= 1.0
    # Guard A sees this read as L4's p.
    assert rep["guards"]["groups"]["l4_etf_trend"]["holm"]["p"] == pytest.approx(d["p_better"])
    ex = rep["exploratory"]
    assert {"gross_d_t", "spy_worst_months", "trend_vs_equal_weight_rho"} <= set(ex)
    assert ex["spy_worst_months"]["k"] >= 1
    assert rep["universe"]["rule"]["size"] == 10 and rep["universe"]["short_rebalances"] == 0
    assert "hindsight" in rep["etf_data"]["survivorship"]
    assert "does NOT cancel" in rep["etf_data"]["survivorship"]          # lr014
    assert rep["start_signal_day"] < rep["comparison_start"]


def test_text_read_names_the_arms(env, capsys):  # noqa: F811
    bt.main(_argv(env, "--no-gate"), fetch=env["fetch"])
    out = capsys.readouterr().out
    assert "Primary d_t (trend - sixty_forty)" in out and "Sharpe sixty_forty" in out
    assert "Control: 60/40 diluted with BIL" in out and "Secondary (decides nothing)" in out
    assert "Guard B (20 random in/out rules" in out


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


# --- lr001 / lr002: signals read adjusted closes, trades are priced as traded --

def _distributing(fetch):
    """The fake bars, with the ETFs' as-traded closes losing a time-varying
    distribution (never a constant multiple of the adjusted ones)."""
    import numpy as np

    def f(tickers, start, end, variant):
        out = fetch(tickers, start, end, variant)
        if variant == bt.UNIVERSE_VARIANT and set(tickers) == set(et.L4_ETFS):
            for t, frame in out.items():
                n = len(frame)
                factor = np.exp((0.0002 if t == "BIL" else 0.00005) * (n - 1 - np.arange(n)))
                frame = frame.copy()
                for col in ("Open", "High", "Low", "Close"):
                    frame[col] = frame[col] * factor
                out[t] = frame
        return out

    return f


def test_the_read_signals_on_adjusted_and_prices_trades_as_traded(env, monkeypatch):  # noqa: F811
    seen = {}
    orig_build, orig_load = et.build_l4_books, bt.load_bars

    def spy_build(closes, cost_model, **kw):
        seen["closes"], seen["trade_prices"] = closes, kw.get("trade_prices")
        out = orig_build(closes, cost_model, **kw)
        seen["books"] = out["books"]
        return out

    def spy_load(symbols, *a, **k):
        data = orig_load(symbols, *a, **k)
        if set(symbols) == set(et.L4_ETFS):
            seen["etf"] = data
        return data

    monkeypatch.setattr(et, "build_l4_books", spy_build)
    monkeypatch.setattr(bt, "load_bars", spy_load)
    bt.main(_argv(env, "--no-gate"), fetch=_distributing(env["fetch"]))
    etf = seen["etf"]
    cal = seen["closes"].index
    adj = etf["adj_close"].reindex(index=cal, columns=list(et.L4_ETFS))
    raw = etf["raw_close"].reindex(index=cal, columns=list(et.L4_ETFS))
    assert not adj.equals(raw)                                         # the check is not vacuous
    assert seen["closes"].equals(adj)                                  # signals and returns: adjusted
    assert seen["trade_prices"].equals(raw)                            # cost prices: as traded
    for arm in ("trend", "sixty_forty"):
        assert seen["books"][arm].cost_price_fallbacks == 0


# --- decision 3 (second 2026-11-30 note): L4 starts the session after its freeze --

def test_l4_starts_on_the_session_after_its_read_other_groups_keep_the_dates_move_rule():
    ps = date(2026, 12, 1)
    assert le.group_start(date(2026, 12, 2), ps, _weekdays, "l4_etf_trend") == date(2026, 12, 3)
    assert le.group_start(date(2027, 1, 15), ps, _weekdays, "l4_etf_trend") == date(2027, 1, 18)
    assert le.group_start(date(2026, 12, 31), ps, _weekdays, "l4_etf_trend") == date(2027, 1, 4)  # 1-1 a holiday
    assert le.group_start(date(2026, 11, 20), ps, _weekdays, "l4_etf_trend") == ps       # never before the lab
    assert le.group_start(date(2027, 1, 15), ps, _weekdays, "l4_etf_trend") != \
        le.group_start(date(2027, 1, 15), ps, _weekdays)
    assert le.group_start(date(2027, 1, 15), ps, _weekdays, "l1_momentum") == date(2027, 2, 1)   # unchanged
    assert le.group_start(date(2027, 1, 15), ps, lambda d: None, "l4_etf_trend") is None


def test_for_monthly_l4_the_first_fill_is_the_first_month_start_after_the_read():
    """L4's first fill is the first month's first session after its read date.
    For a read on a session that is the dates-move rule's start; for a read on a
    weekend or holiday before a month's first session it is that session, one
    month earlier than the dates-move rule would give (the case the decision
    changes)."""
    ps = date(2026, 12, 1)
    d = date(2026, 12, 1)
    earlier = 0
    while d <= date(2027, 12, 31):
        start = le.group_start(d, ps, _weekdays, "l4_etf_trend")
        ff = le.first_fill_on_or_after(start, "monthly", _weekdays)
        assert ff > d and ff.day <= 4 and le.previous_session(ff, _weekdays).month != ff.month, d
        old = le.group_start(d, ps, _weekdays)
        if _weekdays(d):
            assert ff == old, d
        elif ff != old:
            assert (ff.year, ff.month) == (d.year, d.month) and old > ff, d
            earlier += 1
        d = d.fromordinal(d.toordinal() + 1)
    assert earlier >= 1


def test_an_l4_record_carries_its_first_fill_and_the_reads_that_follow(env, capsys):  # noqa: F811
    argv = [a for a in _argv(env, "--freeze") if a not in ("--n-draws", "300")]
    assert bt.main(argv, fetch=env["fetch"], harness_cls=FakeHarness) == 0
    with open(env["out"] / "lab_studies" / "lab_guards_log.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": "2027-01-15T07:30:00+00:00", "trigger": "l4_etf_trend frozen"}) + "\n")
    le.decide_all(env["out"], pinned_end=date(2027, 1, 15), now_utc=datetime(2027, 1, 16, 7, 30, tzinfo=timezone.utc),
                  paper_start=date(2026, 12, 1), is_trading_day=_weekdays)
    rec = json.loads(le.group_path(env["out"], "l4_etf_trend").read_text())
    assert rec["start"] == "2027-01-18" and "after the read" in rec["start_rule"]
    assert rec["first_fill"] == "2027-02-01"
    assert (rec["fidelity_read"], rec["edge_read"]) == ("2027-04-29", "2028-01-31")   # +28 days


def test_a_december_freeze_keeps_the_registered_reads(env, capsys):  # noqa: F811
    argv = [a for a in _argv(env, "--freeze") if a not in ("--n-draws", "300")]
    assert bt.main(argv, fetch=env["fetch"], harness_cls=FakeHarness) == 0
    with open(env["out"] / "lab_studies" / "lab_guards_log.jsonl", "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"at": "2026-12-02T07:30:00+00:00", "trigger": "l4_etf_trend frozen"}) + "\n")
    le.decide_all(env["out"], pinned_end=date(2026, 12, 2), now_utc=datetime(2026, 12, 3, 7, 30, tzinfo=timezone.utc),
                  paper_start=date(2026, 12, 1), is_trading_day=_weekdays)
    rec = json.loads(le.group_path(env["out"], "l4_etf_trend").read_text())
    assert rec["start"] == "2026-12-03" and rec["first_fill"] == "2027-01-04"
    from execution import lab_registry as lr

    l4 = next(s for s in lr.LAB_STUDIES if s.study_id == "L4")
    assert (rec["fidelity_read"], rec["edge_read"]) == (l4.fidelity_read, l4.edge_read) == ("2027-04-01", "2028-01-03")
    assert l4.planned_start == rec["first_fill"]


# --- guard B for L4 reads only its own random rules (fails closed) -------------

def test_l4_guard_b_never_falls_back_to_the_equal_weight_lottery():
    rep = {"guard_inputs": {"e_t_vs_equal_weight": {"window_start": "2015-03-02", "d_t": {"mean_annualized": 0.5}}}}
    b = lab_guards.l4_random_rules_guard(rep)
    assert b["passes"] is False and b["measurable"] is False and "random-rule" in b["reason"]
    ok = {"e_t_mean_annualized": 0.03, "lottery_p90": 0.01, "passes": True, "basis": "x", "n_beaten": 19,
          "n_rules": 20}
    assert lab_guards.l4_random_rules_guard({"guard_inputs": {"random_etf_rules": ok}})["passes"] is True
    bad = {**ok, "passes": False, "reason": "unavailable: 19 of 20 random rules measurable"}
    b = lab_guards.l4_random_rules_guard({"guard_inputs": {"random_etf_rules": bad}})
    assert b["passes"] is False and "19 of 20" in b["reason"]


# --- Rebase onto the FMP bar store (PR 2b, #1599): production L4 (no injected
# fetch) loads its ten ETFs from the store as their own job, never a direct FMP
# call. Every test above injects a fetch, so none of them reached this path.
def _store_from(env, calls, refuse_job=None):  # noqa: F811
    real = bt.load_bars

    def fake_store(symbols, start, end, cache, *, job_name="lab_backtest", force=False):
        calls.append((frozenset(symbols), job_name, force))
        if job_name == refuse_job:
            raise bt.BarsUnavailable("bulk hours only", refused="outside bulk hours")
        return real(symbols, start, end, env["fetch"], cache, match_end=False)

    return fake_store


def test_production_l4_reads_its_etfs_from_the_bar_store_as_their_own_job(env, monkeypatch):  # noqa: F811
    calls = []
    monkeypatch.setattr(bt, "store_bars", _store_from(env, calls))
    assert bt.main(_argv(env, "--coverage-only", "--force")) == 0           # fetch=None: production
    etf = [c for c in calls if c[1] == "lab_backtest:l4_etf"]
    assert len(etf) == 1 and etf[0][0] == frozenset(et.L4_BAR_SYMBOLS) and etf[0][2] is True
    assert [c[1] for c in calls] == ["lab_backtest:l4", "lab_backtest:l4_etf"]   # stock bars unchanged


def test_a_refused_etf_job_builds_nothing_and_exits_refused(env, monkeypatch, capsys):  # noqa: F811
    from data.eod_bar_store import EXIT_REFUSED

    calls = []
    monkeypatch.setattr(bt, "store_bars", _store_from(env, calls, refuse_job="lab_backtest:l4_etf"))
    assert bt.main(_argv(env, "--coverage-only", "--json")) == EXIT_REFUSED
    assert "L4 ETF bars" in capsys.readouterr().err
    assert not list((env["out"] / "lab_studies").glob("l4_*")) if (env["out"] / "lab_studies").exists() else True
