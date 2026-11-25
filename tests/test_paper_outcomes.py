"""tests/test_paper_outcomes.py -- pilots/paper_outcomes.py against a temp SQLite DB.

Never touches the live DB: every test builds its own file under ``tmp_path`` and
passes it as ``db_url``.
"""
from __future__ import annotations

import json
import math
import sqlite3
from datetime import datetime, timedelta

import pytest

from pilots import paper_outcomes as po

_T0 = datetime(2026, 11, 2, 15, 0, 0)  # a Monday


def _make_db(path, *, with_validation=True):
    con = sqlite3.connect(path)
    con.executescript(
        """
        CREATE TABLE paper_closed_trades (
            trade_id INTEGER PRIMARY KEY AUTOINCREMENT, strategy_id TEXT, symbol TEXT, entry_ts TEXT,
            exit_ts TEXT, realized_pnl REAL, realized_pnl_pct REAL, holding_period_days REAL,
            close_reason TEXT, entry_snapshot_id TEXT);
        CREATE TABLE paper_positions (symbol TEXT, strategy_id TEXT, entry_ts TEXT);
        CREATE TABLE paper_entry_snapshots (snapshot_id TEXT PRIMARY KEY, strategy_id TEXT, key_indicators_json TEXT);
        """
    )
    if with_validation:
        con.execute("CREATE TABLE validation_runs (id INTEGER PRIMARY KEY AUTOINCREMENT, strategy_id TEXT, "
                    "recorded_at TEXT, sharpe REAL, summary_json TEXT)")
    con.commit()
    return con


def _trade(con, sid, pct, *, day=0, hold=1.0, pnl=None, snap=None, symbol="AAA"):
    entry = _T0 + timedelta(days=day)
    exit_ = entry + timedelta(days=hold)
    con.execute(
        "INSERT INTO paper_closed_trades (strategy_id, symbol, entry_ts, exit_ts, realized_pnl, realized_pnl_pct, "
        "holding_period_days, close_reason, entry_snapshot_id) VALUES (?,?,?,?,?,?,?,?,?)",
        (sid, symbol, entry.isoformat(sep=" "), exit_.isoformat(sep=" "),
         (pct * 100 if pnl is None and pct is not None else pnl), pct, hold, "signal_sell", snap),
    )


def _snap(con, snap_id, components, sid="main_pipeline"):
    con.execute("INSERT INTO paper_entry_snapshots VALUES (?,?,?)",
                (snap_id, sid, json.dumps({"score_components": components})))


def _url(path):
    return f"sqlite:///{path}"


def _by_id(out, sid):
    return next(s for s in out["strategies"] if s["strategy_id"] == sid)


@pytest.fixture
def db(tmp_path):
    path = tmp_path / "paper.db"
    con = _make_db(path)
    yield con, str(path)
    con.close()


def _commit_out(db, **kw):
    con, path = db
    con.commit()
    return po.compute_paper_outcomes(db_url=_url(path), **kw)


def test_contract_shape_and_min_n(db):
    out = _commit_out(db)
    assert set(out) == {"generated_at", "since", "min_n", "strategies", "modules", "forward_tests", "kelly_pace"}
    assert out["min_n"] == {"stats": 5, "sharpe": 10, "ic": 10}
    assert out["since"] is None
    json.dumps(out, allow_nan=False)  # JSON-serializable, no NaN


def test_empty_database_tables_missing(tmp_path):
    path = tmp_path / "empty.db"
    sqlite3.connect(path).close()
    out = po.compute_paper_outcomes(db_url=_url(path))
    assert out["strategies"] == [] and out["modules"] == [] and out["forward_tests"] == []
    assert "error" not in out


def test_never_raises_on_unreadable_db(tmp_path):
    out = po.compute_paper_outcomes(db_url=_url(tmp_path / "nope" / "missing.db"))
    assert out["strategies"] == [] and out["modules"] == [] and out["forward_tests"] == []
    assert isinstance(out["error"], str) and out["error"]
    out2 = po.compute_paper_outcomes(since="not-a-date", db_url=_url(tmp_path / "x.db"))
    assert "invalid since" in out2["error"]


def test_below_min_n_is_none_with_reason_never_zero(db):
    con, _ = db
    for i in range(3):
        _trade(con, "main_pipeline", 0.01 * (i + 1), day=i)
    s = _by_id(_commit_out(db), "main_pipeline")
    assert s["n_closed"] == 3
    for k in ("win_rate", "expectancy_pct", "median_hold_days", "sharpe_proxy"):
        assert s[k] is None
    assert "n=3 < min 5" in s["reason"]
    assert s["total_realized_pnl"] == pytest.approx(6.0)  # a plain sum is not min-n gated
    assert s["family"] == "main_pipeline"


def test_stats_and_sharpe_proxy_formula(db):
    con, _ = db
    pcts = [0.02, -0.01, 0.03, 0.01, -0.02, 0.04, 0.01, 0.02, -0.005, 0.015]
    for i, p in enumerate(pcts):
        _trade(con, "main_pipeline", p, day=i, hold=2.0)
    s = _by_id(_commit_out(db), "main_pipeline")
    n = len(pcts)
    mean = sum(pcts) / n
    sd = math.sqrt(sum((p - mean) ** 2 for p in pcts) / (n - 1))
    assert s["win_rate"] == pytest.approx(0.7)
    assert s["expectancy_pct"] == pytest.approx(mean)
    assert s["median_hold_days"] == pytest.approx(2.0)
    # One slot holding 2-day trades back to back: 365.25 / 2 periods a year.
    assert s["sharpe_proxy"] == pytest.approx(mean / sd * math.sqrt(365.25 / 2.0), rel=1e-6)
    assert s["trades_per_day"] is not None and s["trades_per_day"] > 0
    assert s["first_trade"] < s["last_trade"]


def test_zero_dispersion_sharpe_is_none(db):
    con, _ = db
    for i in range(10):
        _trade(con, "main_pipeline", 0.01, day=i)
    s = _by_id(_commit_out(db), "main_pipeline")
    assert s["sharpe_proxy"] is None
    assert "zero dispersion" in s["reason"]
    assert s["expectancy_pct"] == pytest.approx(0.01)


def test_nan_and_null_pnl_rows_are_excluded_not_zeroed(db):
    con, _ = db
    for i in range(5):
        _trade(con, "main_pipeline", 0.02, day=i)
    _trade(con, "main_pipeline", None, day=6, pnl=None)
    con.execute("UPDATE paper_closed_trades SET realized_pnl_pct = NULL WHERE trade_id = 1")
    s = _by_id(_commit_out(db), "main_pipeline")
    assert s["n_closed"] == 6
    assert s["win_rate"] is None  # only 4 measurable -> below min 5
    assert "no measurable realized_pnl_pct" in s["reason"]


def test_family_classification(db):
    con, _ = db
    for sid in ("main_pipeline", "module/macd_momentum", "module/control_random",
                "macd-trend/MACD_LongOnly", "Manual Trade", "something-else"):
        _trade(con, sid, 0.01)
    out = _commit_out(db)
    fam = {s["strategy_id"]: s["family"] for s in out["strategies"]}
    assert fam == {
        "main_pipeline": "main_pipeline",
        "module/macd_momentum": "module_sleeve",
        "module/control_random": "module_sleeve",
        "macd-trend/MACD_LongOnly": "forward_test",
        "Manual Trade": "manual",
        "something-else": "other",
    }


def test_open_positions_count_and_trades_per_day(db):
    con, _ = db
    _trade(con, "main_pipeline", 0.01, day=0, hold=0.5)
    con.execute("INSERT INTO paper_positions VALUES ('BBB','main_pipeline',?)",
                ((_T0 + timedelta(days=1)).isoformat(sep=" "),))
    s = _by_id(_commit_out(db), "main_pipeline")
    assert s["n_open"] == 1
    # first trade Mon 2026-11-02, last Tue 2026-11-03 -> 2 weekday sessions; 2 entries.
    assert s["trades_per_day"] == pytest.approx(1.0)


def test_since_filters_closed_trades(db):
    con, _ = db
    for i in range(6):
        _trade(con, "main_pipeline", 0.01, day=i)
    out = _commit_out(db, since="2026-11-05")
    assert _by_id(out, "main_pipeline")["n_closed"] == 4  # exits on 11-05..11-08 (entry day i, exit one day later)
    assert out["since"] == "2026-11-05"


def test_sleeve_vs_control_excess(db):
    con, _ = db
    for i in range(6):
        _trade(con, "module/macd_momentum", 0.03, day=i)
        _trade(con, "module/control_random", 0.005, day=i)
    for i in range(3):
        _trade(con, "module/rsi_signal", 0.05, day=i)  # below min n
    out = _commit_out(db)
    mods = {m["module"]: m for m in out["modules"]}
    sl = mods["macd_momentum"]["sleeve"]
    assert sl["strategy_id"] == "module/macd_momentum"
    assert sl["n_closed"] == 6
    assert sl["expectancy_pct"] == pytest.approx(0.03)
    assert sl["excess_vs_control_pct"] == pytest.approx(0.025)
    assert sl["reason"] is None
    short = mods["rsi_signal"]["sleeve"]
    assert short["excess_vs_control_pct"] is None and "below min" in short["reason"]
    assert "module/control_random" not in mods and "control_random" not in mods


def test_sleeve_without_control_has_no_excess(db):
    con, _ = db
    for i in range(6):
        _trade(con, "module/macd_momentum", 0.03, day=i)
    sl = {m["module"]: m for m in _commit_out(db)["modules"]}["macd_momentum"]["sleeve"]
    assert sl["excess_vs_control_pct"] is None
    assert "no usable control" in sl["reason"]


def test_pipeline_attribution_rank_ic_and_terciles(db):
    con, _ = db
    # module points rise with pnl -> IC = +1, top tercile beats bottom.
    for i in range(12):
        _snap(con, f"s{i}", {"macd_momentum": float(i), "flat": 1.0})
        _trade(con, "main_pipeline", 0.001 * i, day=i, snap=f"s{i}")
    mods = {m["module"]: m for m in _commit_out(db)["modules"]}
    a = mods["macd_momentum"]["pipeline_attribution"]
    assert a["n"] == 12
    assert a["spearman_ic"] == pytest.approx(1.0)
    assert a["top_tercile_expectancy_pct"] > a["bottom_tercile_expectancy_pct"]
    assert mods["macd_momentum"]["sleeve"] is None
    flat = mods["flat"]["pipeline_attribution"]
    assert flat["spearman_ic"] is None and "constant" in flat["reason"]
    assert flat["top_tercile_expectancy_pct"] is None and flat["bottom_tercile_expectancy_pct"] is None


def test_pipeline_attribution_below_min_n(db):
    con, _ = db
    for i in range(4):
        _snap(con, f"s{i}", {"macd_momentum": float(i)})
        _trade(con, "main_pipeline", 0.01 * i, day=i, snap=f"s{i}")
    a = {m["module"]: m for m in _commit_out(db)["modules"]}["macd_momentum"]["pipeline_attribution"]
    assert a["n"] == 4 and a["spearman_ic"] is None
    assert a["top_tercile_expectancy_pct"] is None and "n=4 < min 10" in a["reason"]


def test_trades_without_snapshot_are_skipped(db):
    con, _ = db
    for i in range(12):
        _trade(con, "main_pipeline", 0.01 * i, day=i, snap=None)
    assert _commit_out(db)["modules"] == []


def test_forward_tests_carry_backtest_numbers(db):
    con, _ = db
    sid = "macd-trend/MACD_LongOnly"
    for i in range(5):
        _trade(con, sid, 0.01, day=i)
    con.execute("INSERT INTO validation_runs (strategy_id, recorded_at, sharpe, summary_json) VALUES "
                "('macd_trend','2026-11-01 00:00:00',0.4,'{}')")
    con.execute("INSERT INTO validation_runs (strategy_id, recorded_at, sharpe, summary_json) VALUES "
                "('macd_trend','2026-11-20 00:00:00',0.56,'{\"win_rate\": 0.44}')")
    ft = _commit_out(db)["forward_tests"]
    assert [f["strategy_id"] for f in ft] == [sid]
    f = ft[0]
    assert f["n_closed"] == 5 and f["win_rate"] == pytest.approx(1.0)
    assert f["backtest_sharpe"] == pytest.approx(0.56)  # the latest run wins
    assert f["backtest_win_rate"] == pytest.approx(0.44)


def test_forward_test_without_validation_history_is_none_with_reason(tmp_path):
    path = tmp_path / "nov.db"
    con = _make_db(path, with_validation=False)
    _trade(con, "rsi-reversal/RSI14_LongShort", 0.01)
    con.commit()
    f = po.compute_paper_outcomes(db_url=_url(path))["forward_tests"][0]
    con.close()
    assert f["backtest_sharpe"] is None and f["backtest_win_rate"] is None
    assert "no validation_runs row" in f["reason"]


def test_helpers_rank_and_spearman():
    assert po._average_ranks([3.0, 1.0, 1.0, 2.0]) == [4.0, 1.5, 1.5, 3.0]
    assert po._spearman([1, 2, 3, 4], [4, 3, 2, 1]) == pytest.approx(-1.0)
    assert po._spearman([1, 1, 1], [1, 2, 3]) is None


def test_operator_excluded_trade_is_filtered_and_counted(db, monkeypatch):
    from execution import model_trade_policy as mtp

    con, _ = db
    # trade_id 1 = the excluded one (same key shape as the real EXCLUDED_TRADES rows).
    monkeypatch.setattr(mtp, "EXCLUDED_TRADES", {
        (1, "SPY", _T0.isoformat() + "+00:00"): "test: ruled out"})
    _trade(con, "main_pipeline", -0.50, day=0, symbol="SPY", snap="sx")
    _snap(con, "sx", {"macd_momentum": 99.0})
    for i in range(1, 8):
        _trade(con, "main_pipeline", 0.01, day=i, snap=f"s{i}")
        _snap(con, f"s{i}", {"macd_momentum": float(i)})
    # a manual trade on the same symbol/entry must NOT be excluded (policy is pipeline-only)
    _trade(con, "Manual Trade", -0.1, day=0, symbol="SPY")
    out = _commit_out(db)
    s = _by_id(out, "main_pipeline")
    assert s["n_closed"] == 7 and s["excluded"] == 1
    assert s["expectancy_pct"] == pytest.approx(0.01)  # the -50% row is not in the figures
    assert "excluded" not in _by_id(out, "Manual Trade")
    assert _by_id(out, "Manual Trade")["n_closed"] == 1
    attr = {m["module"]: m for m in out["modules"]}["macd_momentum"]["pipeline_attribution"]
    assert attr["n"] == 7  # the excluded trade's snapshot is not attributed


def test_no_excluded_field_when_nothing_is_excluded(db):
    con, _ = db
    _trade(con, "main_pipeline", 0.01)
    assert "excluded" not in _by_id(_commit_out(db), "main_pipeline")


def test_sharpe_proxy_does_not_grow_with_overlapping_positions(tmp_path):
    """Same trade returns and holds, sequential vs all entered the same day: the
    annualization is per holding period, so concurrency must not inflate it."""
    pcts = [0.02, -0.01, 0.03, 0.01, -0.02, 0.04, 0.01, 0.02, -0.005, 0.015]
    out = {}
    for label, days in (("seq", range(0, 30, 3)), ("overlap", [0] * 10)):
        path = tmp_path / f"{label}.db"
        con = _make_db(path)
        for d, p in zip(days, pcts):
            _trade(con, "main_pipeline", p, day=d, hold=3.0)
        con.commit()
        con.close()
        out[label] = _by_id(po.compute_paper_outcomes(db_url=_url(path)), "main_pipeline")["sharpe_proxy"]
    assert out["seq"] is not None
    assert out["overlap"] == pytest.approx(out["seq"], rel=1e-9)


def test_flat_positions_are_not_counted_as_open(tmp_path):
    path = tmp_path / "flat.db"
    con = _make_db(path)
    con.execute("ALTER TABLE paper_positions ADD COLUMN qty REAL")
    _trade(con, "main_pipeline", 0.01, day=0, hold=0.5)
    ts = (_T0 + timedelta(days=1)).isoformat(sep=" ")
    con.execute("INSERT INTO paper_positions VALUES ('BBB','main_pipeline',?, 10.0)", (ts,))
    con.execute("INSERT INTO paper_positions VALUES ('CCC','main_pipeline',?, 0.0)",
                ((_T0 + timedelta(days=-20)).isoformat(sep=" "),))
    con.commit()
    con.close()
    s = _by_id(po.compute_paper_outcomes(db_url=_url(path)), "main_pipeline")
    assert s["n_open"] == 1
    assert s["first_trade"].startswith("2026-11-02")  # the flat row's older entry is ignored
