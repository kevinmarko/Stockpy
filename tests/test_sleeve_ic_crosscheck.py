"""Tests for signals/sleeve_ic_crosscheck.py (backlog F6) and its CLI/report wiring."""
from __future__ import annotations

import json
import sqlite3
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import pytest

from signals import sleeve_ic_crosscheck as xc

START = datetime(2026, 10, 1, tzinfo=timezone.utc)
END = datetime(2026, 11, 20, tzinfo=timezone.utc)


def _trades(sid, pcts, *, day0=START + timedelta(days=5)):
    return [{"strategy_id": sid, "realized_pnl_pct": p, "exit_ts": (day0 + timedelta(days=i)).isoformat()}
            for i, p in enumerate(pcts)]


def _ic(mean, n_days=20, status="ok"):
    return {"status": status, "mean_ic": mean, "n_days": n_days, "n_eff": n_days / 10, "t_nw": None}


# Planted disagreement: alpha ranks names well (IC +0.08) but its sleeve loses;
# beta ranks names backwards (IC -0.06) but its sleeve wins.
PLANTED_TRADES = (
    _trades("module/alpha", [-0.01] * 6)
    + _trades("module/beta", [0.02] * 6)
    + _trades("module/gamma", [0.005] * 6)
    + _trades("module/delta", [0.01] * 6)
    + _trades("module/control_random", [0.0] * 6)
)
PLANTED_IC = {"alpha": _ic(0.08), "beta": _ic(-0.06), "gamma": _ic(0.0), "delta": _ic(0.04)}


def _row(out, m):
    return next(r for r in out["modules"] if r["module"] == m)


def test_planted_disagreement_is_flagged():
    out = xc.build_crosscheck(PLANTED_TRADES, PLANTED_IC, window_start=START, window_end=END)
    assert out["n_comparable"] == 4
    assert "ic_positive_sleeve_losing" in _row(out, "alpha")["flags"]
    assert "ic_negative_sleeve_winning" in _row(out, "beta")["flags"]
    assert "rank_gap" in _row(out, "alpha")["flags"] and "rank_gap" in _row(out, "beta")["flags"]
    assert _row(out, "gamma")["flags"] == [] and _row(out, "delta")["flags"] == []
    assert out["flagged"] == ["alpha", "beta"]
    # IC ranks beta<gamma<delta<alpha; returns alpha<gamma<delta<beta: sum d^2 = 18 -> rho = -0.8
    assert out["rank_correlation"] == pytest.approx(-0.8)
    assert _row(out, "alpha")["sleeve_excess_vs_control_pct"] == pytest.approx(-0.01)
    assert _row(out, "alpha")["sleeve_n_measured"] == 6
    json.dumps(out, allow_nan=False)


def test_agreement_gives_positive_rank_correlation_and_no_flags():
    ic = {"alpha": _ic(-0.01), "beta": _ic(0.06), "gamma": _ic(0.01), "delta": _ic(0.02)}
    out = xc.build_crosscheck(PLANTED_TRADES, ic, window_start=START, window_end=END)
    assert out["rank_correlation"] == pytest.approx(1.0)
    assert out["flagged"] == []


def test_sleeve_below_min_n_is_unavailable_and_never_flagged():
    trades = _trades("module/alpha", [-0.05] * (xc.MIN_SLEEVE_N - 1))
    out = xc.build_crosscheck(trades, {"alpha": _ic(0.2)}, window_start=START, window_end=END)
    r = _row(out, "alpha")
    assert r["sleeve_expectancy_pct"] is None and r["comparable"] is False
    assert "unavailable" in r["sleeve_reason"]
    assert r["flags"] == []
    assert r["sleeve_n_closed"] == xc.MIN_SLEEVE_N - 1
    assert out["rank_correlation"] is None and "unavailable" in out["rank_correlation_reason"]


def test_short_ic_or_missing_ic_is_unavailable():
    ic = {"alpha": _ic(0.1, n_days=xc.MIN_IC_DAYS - 1, status="immature")}
    out = xc.build_crosscheck(_trades("module/alpha", [-0.01] * 6) + _trades("module/beta", [0.01] * 6),
                              ic, window_start=START, window_end=END)
    a, b = _row(out, "alpha"), _row(out, "beta")
    assert a["ic_mean"] is None and "immature" in a["ic_reason"]
    assert b["ic_status"] == "unavailable" and "no IC panel rows" in b["ic_reason"]
    assert out["n_comparable"] == 0 and out["flagged"] == []


def test_trades_outside_the_window_and_unmeasurable_pnl_are_excluded():
    trades = (_trades("module/alpha", [0.01] * 5)
              + _trades("module/alpha", [-0.5] * 3, day0=START - timedelta(days=10))  # before window
              + [{"strategy_id": "module/alpha", "realized_pnl_pct": None, "exit_ts": END.isoformat()},
                 {"strategy_id": "main_pipeline", "realized_pnl_pct": -0.9, "exit_ts": END.isoformat()}])
    out = xc.build_crosscheck(trades, {}, window_start=START, window_end=END)
    r = _row(out, "alpha")
    assert r["sleeve_n_closed"] == 6 and r["sleeve_n_measured"] == 5
    assert r["sleeve_expectancy_pct"] == pytest.approx(0.01)
    assert [m["module"] for m in out["modules"]] == ["alpha"]  # main_pipeline is not a sleeve


def test_no_control_means_no_excess():
    out = xc.build_crosscheck(_trades("module/alpha", [0.01] * 6), {}, window_start=START, window_end=END)
    assert _row(out, "alpha")["sleeve_excess_vs_control_pct"] is None
    assert out["control"]["expectancy_pct"] is None and out["control"]["reason"]


def test_spearman_edge_cases():
    assert xc.spearman([1.0], [2.0]) is None
    assert xc.spearman([1.0, 1.0, 1.0], [1.0, 2.0, 3.0]) is None
    assert xc.spearman([1.0, 2.0, 3.0], [30.0, 20.0, 10.0]) == pytest.approx(-1.0)


# ---------------------------------------------------------------------------
# end to end: real module_ic_stats on a synthetic panel + closes
# ---------------------------------------------------------------------------
def _synthetic_panel_and_closes(n_sym=20, n_days=45, horizon=10, seed=7):
    rng = np.random.default_rng(seed)
    dates = pd.bdate_range("2026-09-01", periods=n_days)
    syms = [f"S{i:02d}" for i in range(n_sym)]
    closes = pd.DataFrame(100 * np.exp(np.cumsum(rng.normal(0, 0.02, (n_days, n_sym)), axis=0)),
                          index=dates, columns=syms)
    fwd = closes.shift(-horizon) / closes - 1.0
    rows = []
    for d in dates:
        f = fwd.loc[d]
        noise = rng.normal(0, 1, n_sym)
        for j, s in enumerate(syms):
            fv = 0.0 if np.isnan(f[s]) else float(f[s])
            rows.append((d, s, "alpha", fv))           # score = future return: IC ~ +1
            rows.append((d, s, "beta", -fv))           # IC ~ -1
            rows.append((d, s, "gamma", float(noise[j])))  # IC ~ 0
            rows.append((d, s, "delta", fv + 0.02 * float(noise[j])))  # IC high but < alpha
    panel = pd.DataFrame(rows, columns=["trading_date", "symbol", "module", "raw_score"])
    return panel, closes, dates


def test_collect_crosscheck_end_to_end_with_planted_disagreement(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS", 10)
    panel, closes, dates = _synthetic_panel_and_closes()
    end = datetime(dates[-1].year, dates[-1].month, dates[-1].day, 21, tzinfo=timezone.utc)
    trades = [dict(t, exit_ts=(end - timedelta(days=2)).isoformat()) for t in PLANTED_TRADES]
    out = xc.collect_crosscheck(
        weeks=9, end=end,
        sleeve_loader=lambda a, b: trades,
        panel_loader=lambda a, b, m: panel,
        closes_loader=lambda s, a, b: closes,
    )
    assert "error" not in out
    assert out["ic_horizon_days"] == 10 and out["weeks"] == 9
    a = _row(out, "alpha")
    assert a["ic_mean"] > 0.9 and a["ic_n_days"] >= xc.MIN_IC_DAYS
    assert _row(out, "beta")["ic_mean"] < -0.9
    assert abs(_row(out, "gamma")["ic_mean"]) < 0.3
    assert "ic_positive_sleeve_losing" in a["flags"]
    assert "ic_negative_sleeve_winning" in _row(out, "beta")["flags"]
    assert out["rank_correlation"] == pytest.approx(-0.8)
    assert any("alpha" in line and "ic_positive_sleeve_losing" in line for line in xc.render(out))


def test_collect_crosscheck_never_raises():
    def boom(*a):
        raise RuntimeError("db locked")

    out = xc.collect_crosscheck(weeks=4, end=END, sleeve_loader=boom,
                                panel_loader=lambda *a: pd.DataFrame(), closes_loader=lambda *a: pd.DataFrame())
    assert "db locked" in out["error"] and out["window_end"] == END.isoformat()
    assert any("unavailable" in line for line in xc.render(out))


def test_readers_on_a_real_sqlite_db(tmp_path):
    from db_config import create_readonly_db_engine

    path = tmp_path / "x.db"
    con = sqlite3.connect(path)
    con.executescript(
        "CREATE TABLE paper_closed_trades (strategy_id TEXT, symbol TEXT, realized_pnl_pct REAL, exit_ts TEXT);"
        "CREATE TABLE price_bars (symbol TEXT, date TEXT, close REAL);")
    con.execute("INSERT INTO paper_closed_trades VALUES ('module/alpha','AAA',0.01,'2026-11-10 15:00:00')")
    con.execute("INSERT INTO paper_closed_trades VALUES ('module/alpha','AAA',0.01,'2026-09-10 15:00:00')")
    con.execute("INSERT INTO paper_closed_trades VALUES ('main_pipeline','AAA',0.01,'2026-11-10 15:00:00')")
    con.execute("INSERT INTO price_bars VALUES ('AAA','2026-11-10',10.0)")
    con.execute("INSERT INTO price_bars VALUES ('BBB','2026-11-10',20.0)")
    con.commit()
    con.close()
    eng = create_readonly_db_engine(f"sqlite:///{path}")
    try:
        rows = xc._read_sleeve_trades(eng, START, END)
        assert [r["strategy_id"] for r in rows] == ["module/alpha"]
        closes = xc._read_closes(eng, ["AAA", "BBB"], START.date(), END.date())
        assert list(closes.columns) == ["AAA", "BBB"] and closes.iloc[0]["BBB"] == 20.0
    finally:
        eng.dispose()


def test_cli_json_and_report_flag(monkeypatch, capsys):
    from scripts import sleeve_ic_crosscheck as cli

    canned = xc.build_crosscheck(PLANTED_TRADES, PLANTED_IC, window_start=START, window_end=END)
    monkeypatch.setattr(xc, "collect_crosscheck", lambda **k: canned)
    assert cli.main(["--json"]) == 0
    assert json.loads(capsys.readouterr().out)["flagged"] == ["alpha", "beta"]
    assert cli.main([]) == 0
    assert "SLEEVE vs IC CROSS-CHECK" in capsys.readouterr().out
    monkeypatch.setattr(xc, "collect_crosscheck", lambda **k: {"error": "x", "window_start": None,
                                                               "window_end": None})
    assert cli.main([]) == 1


def test_paper_outcome_report_crosscheck_section(monkeypatch, capsys):
    from scripts import paper_outcome_report as rep

    canned = xc.build_crosscheck(PLANTED_TRADES, PLANTED_IC, window_start=START, window_end=END)
    monkeypatch.setattr(xc, "collect_crosscheck", lambda **k: canned)
    monkeypatch.setattr(rep, "compute_paper_outcomes", lambda **k: {
        "generated_at": "t", "since": None, "min_n": {}, "strategies": [], "modules": [],
        "forward_tests": [], "kelly_pace": {"status": "unavailable", "reason": "pace is 0", "n_sample": 0,
                                            "kelly_min_trades": 30, "trades_needed": 30,
                                            "trades_per_week": 0.0, "observed_weeks": 4.0,
                                            "kelly_sample_start_date": "2026-11-17", "projected_date": None}})
    assert rep.main(["--crosscheck"]) == 0
    text = capsys.readouterr().out
    assert "SLEEVE vs IC CROSS-CHECK" in text and "ic_positive_sleeve_losing" in text
    assert "KELLY SAMPLE PACE" in text and "pace is 0" in text
