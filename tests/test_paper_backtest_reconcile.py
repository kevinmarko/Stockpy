"""scripts/paper_backtest_reconcile.py: live main_pipeline paper trades vs the paper-rules backtest."""
import json
import math
from datetime import date

import numpy as np
import pandas as pd
import pytest
from sqlalchemy import text

from data.historical_store import _PRICE_BARS_DDL
from data.paper_account_store import PaperAccountStore
from scripts import paper_backtest_reconcile as pbr

DAYS = pd.bdate_range("2026-07-01", "2026-11-25")


def _flat_bars(level=100.0, spread=1.0):
    return pd.DataFrame({"Open": level, "High": level + spread, "Low": level - spread, "Close": level},
                        index=DAYS)


def _aaa_bars():
    """Flat at 100 (ATR ~ 2, stop at 95 for a 2.5x stop), then slides to 88 after 2026-10-05."""
    df = _flat_bars()
    slide = DAYS >= pd.Timestamp("2026-10-05")
    path = np.linspace(97.0, 88.0, int(slide.sum()))
    df.loc[slide, ["Open", "Close"]] = np.column_stack([path, path])
    df.loc[slide, "High"] = path + 1.0
    df.loc[slide, "Low"] = path - 1.0
    return df


def _insert_bars(conn, symbol, df):
    for d, r in df.iterrows():
        conn.execute(text("INSERT INTO price_bars (symbol, date, open, high, low, close, adj_close, volume, "
                          "source, fetched_at) VALUES (:s, :d, :o, :h, :l, :c, :c, 1000, 'test', '2026-11-25')"),
                     {"s": symbol, "d": d.date().isoformat(), "o": float(r.Open), "h": float(r.High),
                      "l": float(r.Low), "c": float(r.Close)})


def _closed(conn, *, sym, entry_ts, exit_ts, entry, exit_, reason, strategy="main_pipeline"):
    pnl = (exit_ - entry) * 10
    conn.execute(text(
        "INSERT INTO paper_closed_trades (strategy_id, symbol, side, qty, entry_ts, entry_price, exit_ts, "
        "exit_price, commission, realized_pnl, realized_pnl_pct, holding_period_days, close_reason, "
        "bridge_status) VALUES (:st, :s, 'buy', 10, :e, :ep, :x, :xp, 0, :pnl, :pct, 5, :r, 'not_attempted')"),
        {"st": strategy, "s": sym, "e": entry_ts, "ep": entry, "x": exit_ts, "xp": exit_, "pnl": pnl,
         "pct": pnl / (entry * 10), "r": reason})


@pytest.fixture
def ledger(tmp_path):
    url = f"sqlite:///{tmp_path / 'reconcile.db'}"
    PaperAccountStore(db_url=url)  # creates the ledger tables
    store = PaperAccountStore(db_url=url)
    with store.engine.begin() as conn:
        conn.execute(text(_PRICE_BARS_DDL))
        _insert_bars(conn, "SPY", _flat_bars(500.0, 2.0))
        _insert_bars(conn, "AAA", _aaa_bars())
        _insert_bars(conn, "BBB", _flat_bars(50.0, 0.5))
        # AAA: stop level 95 breached ~10-07, closed late on RISK REDUCE at 88.
        _closed(conn, sym="AAA", entry_ts="2026-10-01 14:00:00", exit_ts="2026-10-20 15:00:00",
                entry=100.0, exit_=88.0, reason="risk_reduce")
        # BBB: small winner, no backtest twin.
        _closed(conn, sym="BBB", entry_ts="2026-10-01 14:00:00", exit_ts="2026-10-09 15:00:00",
                entry=50.0, exit_=51.0, reason="risk_reduce")
        # EEE: a loser with no stored bars at all (MAE must be NaN -> null).
        _closed(conn, sym="EEE", entry_ts="2026-10-02 14:00:00", exit_ts="2026-10-09 15:00:00",
                entry=20.0, exit_=19.0, reason="risk_reduce")
        # A later stop_atr exit (outside the window) dates when the stop went live.
        _closed(conn, sym="BBB", entry_ts="2026-11-10 14:00:00", exit_ts="2026-11-23 15:00:00",
                entry=50.0, exit_=49.0, reason="stop_atr")
        # Not main_pipeline: never read.
        _closed(conn, sym="ZZZ", entry_ts="2026-10-01 14:00:00", exit_ts="2026-10-09 15:00:00",
                entry=10.0, exit_=1.0, reason="risk_reduce", strategy="module/macro_regime")
    return PaperAccountStore(db_url=url, readonly=True)


BACKTEST = [
    # AAA twin: entered a session later at a 3% higher price, stopped out 10-07.
    {"symbol": "AAA", "entry_date": "2026-10-02T00:00:00", "entry_price": 103.0,
     "exit_date": "2026-10-07", "exit_price": 95.0, "reason": "stop_atr", "shares": 10, "pnl": -81.0},
    # CCC: a backtest trade the live pipeline never made.
    {"symbol": "CCC", "entry_date": "2026-10-05", "entry_price": 30.0, "exit_date": "2026-10-12",
     "exit_price": 31.0, "reason": "risk_reduce", "shares": 5, "pnl": 4.0},
]


def _report(store, backtest=None):
    bt = pbr.normalize_backtest_trades(backtest) if backtest is not None else None
    return pbr.collect(date(2026, 9, 28), date(2026, 10, 31), backtest=bt, store=store)


def _by_symbol(rep):
    return {t["symbol"]: t for t in rep["trades"]}


def test_stop_that_should_have_fired_is_stop_not_applied(ledger):
    rep = _report(ledger)
    aaa = _by_symbol(rep)["AAA"]
    assert aaa["entry_atr_bars"] == pytest.approx(2.0, rel=1e-6)
    assert aaa["stop"]["stop_level"] == pytest.approx(95.0, rel=1e-6)
    assert aaa["stop"]["breached"] is True
    assert aaa["stop"]["first_breach_date"] < "2026-10-20"
    # The stop first fired live on 2026-11-23, after this breach: not running yet.
    assert aaa["stop"]["stop_rule_live"] is False
    assert "stop_not_applied" in aaa["gaps"]
    assert "stop_not_applied" not in _by_symbol(rep)["BBB"]["gaps"]
    assert rep["summary"]["gap_counts"]["stop_not_applied"] == 1


def test_stop_exit_is_never_stop_not_applied():
    bars = _aaa_bars()
    row = {"trade_id": 1, "symbol": "AAA", "side": "BUY", "entry_ts": "2026-10-01T14:00:00+00:00",
           "entry_price": 100.0, "exit_ts": "2026-10-20T15:00:00+00:00", "exit_price": 88.0,
           "close_reason": "stop_atr", "realized_pnl_pct": -0.12}
    rep = pbr.build_report(closed=[row], open_rows=[], all_pipeline_closed=[row],
                           bars_by_symbol={"AAA": bars}, backtest=None,
                           start=date(2026, 9, 1), end=date(2026, 10, 31))
    assert rep["trades"][0]["stop"]["breached"] is True
    assert rep["trades"][0]["gaps"] == []


def test_gap_classes_against_backtest(ledger):
    rep = _report(ledger, BACKTEST)
    t = _by_symbol(rep)
    assert t["AAA"]["backtest_match"]["symbol"] == "AAA"
    assert t["AAA"]["backtest_match"]["entry_session_offset"] == -1
    assert {"exit_timing_later", "entry_price_gap", "stop_not_applied"} <= set(t["AAA"]["gaps"])
    assert "missing_in_backtest" in t["BBB"]["gaps"]
    assert [b["symbol"] for b in rep["missing_in_live"]] == ["CCC"]
    g = rep["summary"]["gap_counts"]
    assert g["missing_in_live"] == 1 and g["exit_timing_later"] == 1 and g["entry_price_gap"] == 1
    assert g["missing_in_backtest"] == 2  # BBB and EEE
    assert rep["summary"]["backtest"]["trades"] == 2
    assert rep["summary"]["backtest"]["net"]["n"] == 2


def test_no_backtest_reports_unavailable_not_zero(ledger):
    rep = _report(ledger)
    assert rep["backtest_supplied"] is False and rep["backtest_note"]
    g = rep["summary"]["gap_counts"]
    assert g["missing_in_backtest"] is None and g["missing_in_live"] is None
    assert all(t["backtest_match"] is None for t in rep["trades"])
    assert rep["summary"]["backtest"] is None


def test_main_pipeline_only_and_window(ledger):
    rep = _report(ledger)
    assert sorted(_by_symbol(rep)) == ["AAA", "BBB", "EEE"]  # ZZZ (sleeve) and the 11-10 BBB left out
    hist = rep["summary"]["exit_rule_history"]
    assert rep["summary"]["stop_atr_first_fired"] == "2026-11-23"
    assert hist["risk_reduce"]["first_exit"] == "2026-10-09" and hist["risk_reduce"]["count"] == 3


def test_spy_return_holding_and_mae(ledger):
    rep = _report(ledger)
    t = _by_symbol(rep)
    assert t["AAA"]["spy_return"] == pytest.approx(0.0)
    assert t["AAA"]["holding_sessions"] == 13
    assert t["AAA"]["return_gross"] == pytest.approx(-0.12)
    assert -0.12 < t["AAA"]["mae_before_exit"] < -0.05 and t["AAA"]["mae_measured"] is True
    # Loser without bars: MAE unmeasured (null), never 0.
    assert t["EEE"]["mae_measured"] is False and t["EEE"]["mae_before_exit"] is None
    assert t["EEE"]["spy_return"] == pytest.approx(0.0)
    assert t["BBB"]["mae_before_exit"] is None  # winners are not measured
    m = rep["summary"]["live_losers_mae"]
    assert m == {**m, "losers": 2, "measured": 1, "unmeasured": 1}


def test_breakeven_math():
    s = pbr.return_stats([0.02, 0.04, -0.06])
    assert s["win_rate"] == pytest.approx(2 / 3)
    assert s["avg_win"] == pytest.approx(0.03) and s["avg_loss"] == pytest.approx(-0.06)
    assert s["payoff_ratio"] == pytest.approx(0.5)
    assert s["breakeven_win_rate"] == pytest.approx(1 / 1.5)
    assert s["win_rate_minus_breakeven"] == pytest.approx(0.0)
    # The 2026-11 live shape: +1.3% wins, -8.8% losses -> break-even win rate ~87%.
    s = pbr.return_stats([0.013, -0.088])
    assert s["breakeven_win_rate"] == pytest.approx(1 / (1 + 0.013 / 0.088))


def test_breakeven_unmeasurable_is_none():
    assert pbr.return_stats([])["win_rate"] is None
    s = pbr.return_stats([0.01, 0.02, None, float("nan")])
    assert s["n"] == 2 and s["avg_loss"] is None and s["payoff_ratio"] is None
    assert s["breakeven_win_rate"] is None


def test_stop_level_is_lookahead_free():
    """Mutating every bar on/after the entry date leaves the entry ATR and stop bit-identical."""
    bars = _aaa_bars()
    entry = date(2026, 10, 1)
    atr = pbr.entry_atr_from_bars(bars, entry)
    rng = np.random.default_rng(7)
    mutated = bars.copy()
    future = mutated.index >= pd.Timestamp(entry)
    mutated.loc[future] = rng.uniform(1.0, 500.0, size=(int(future.sum()), 4))
    assert pbr.entry_atr_from_bars(mutated, entry) == atr
    s1 = pbr.stop_breach(bars, entry, date(2026, 10, 20), 100.0, 88.0, atr, 2.5)
    s2 = pbr.stop_breach(mutated, entry, date(2026, 10, 20), 100.0, 88.0,
                         pbr.entry_atr_from_bars(mutated, entry), 2.5)
    assert s1["stop_level"] == s2["stop_level"]
    # ...while the pre-entry bars do drive it.
    widened = bars.copy()
    past = widened.index < pd.Timestamp(entry)
    widened.loc[past, "High"] += 3.0
    assert pbr.entry_atr_from_bars(widened, entry) > atr


def test_atr_unmeasurable_without_enough_bars():
    bars = _flat_bars().iloc[:10]
    assert pbr.entry_atr_from_bars(bars, DAYS[10].date()) is None
    out = pbr.stop_breach(bars, DAYS[10].date(), DAYS[12].date(), 100.0, 50.0, None, 2.5)
    assert out["breached"] is None and out["reason"] == "atr_unavailable"


def test_session_distance_and_matching_window():
    cal = [d.date() for d in DAYS]
    assert pbr.session_distance(date(2026, 10, 2), date(2026, 10, 9), cal) == 5
    assert pbr.session_distance(date(2026, 10, 9), date(2026, 10, 2), cal) == -5
    live = [{"symbol": "A", "entry_day": date(2026, 10, 1)}]
    bt = [{"symbol": "A", "entry_day": date(2026, 10, 7)}, {"symbol": "A", "entry_day": date(2026, 10, 2)}]
    assert pbr.match_trades(live, bt, max_sessions=3, calendar=cal) == {0: 1}
    assert pbr.match_trades(live, bt[:1], max_sessions=3, calendar=cal) == {}


def test_cli_json_and_text(ledger, tmp_path, monkeypatch, capsys):
    path = tmp_path / "bt.json"
    path.write_text(json.dumps({"trades": BACKTEST}))
    real = pbr.collect
    monkeypatch.setattr(pbr, "collect", lambda *a, **k: real(*a, **{**k, "store": ledger}))
    assert pbr.main(["--start", "2026-09-28", "--end", "2026-10-31", "--backtest-trades", str(path),
                     "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["summary"]["gap_counts"]["missing_in_live"] == 1
    assert not any(isinstance(v, float) and math.isnan(v) for v in out["summary"]["live"]["gross"].values())
    assert pbr.main(["--start", "2026-09-28", "--end", "2026-10-31"]) == 0
    txt = capsys.readouterr().out
    assert "stop_not_applied" in txt and "break-even win rate" in txt and "NOTE:" in txt
    assert pbr.main(["--backtest-trades", str(tmp_path / "missing.json")]) == 2
