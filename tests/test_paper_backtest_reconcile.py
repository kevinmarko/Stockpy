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
    # The stop first fired live on 2026-11-23, after this breach: unknown whether it was active
    # (never claimed "not running").
    assert aaa["stop"]["stop_rule_live"] is None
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


# ---- statistics-review fixes (findings 5, 6 and the Low items) ----------------

def _mae_bars():
    idx = pd.bdate_range("2026-10-01", "2026-10-08")
    return pd.DataFrame({"Open": 100.0, "High": 101.0, "Low": [90.0, 97.0, 96.0, 99.0, 99.0, 99.0],
                         "Close": 100.0}, index=idx)


def test_mae_post_fill_ignores_entry_day_low_and_whole_day_keeps_it():
    bars = _mae_bars()
    post = pbr.max_adverse_excursion(bars, date(2026, 10, 1), date(2026, 10, 5), 100.0)
    whole = pbr.max_adverse_excursion(bars, date(2026, 10, 1), date(2026, 10, 5), 100.0, whole_day=True)
    assert post == pytest.approx(-0.04)
    assert whole == pytest.approx(-0.10)   # includes the pre-fill 90 low
    assert post > whole


def test_mae_report_headline_is_post_fill_with_whole_day_field():
    bars = _mae_bars()
    row = {"trade_id": 1, "symbol": "AAA", "side": "buy", "entry_ts": "2026-10-01T14:00:00+00:00",
           "entry_price": 100.0, "exit_ts": "2026-10-05T15:00:00+00:00", "exit_price": 97.0,
           "close_reason": "risk_reduce", "realized_pnl_pct": -0.03}
    rep = pbr.build_report(closed=[row], open_rows=[], all_pipeline_closed=[row], bars_by_symbol={"AAA": bars},
                           backtest=None, start=date(2026, 9, 1), end=date(2026, 10, 31))
    t = rep["trades"][0]
    assert t["mae_before_exit"] == pytest.approx(-0.04) and t["mae_whole_day_low"] == pytest.approx(-0.10)
    m = rep["summary"]["live_losers_mae"]
    assert m["mean"] == pytest.approx(-0.04) and m["whole_day_low_mean"] == pytest.approx(-0.10)
    assert "whole-day-low version" in pbr.format_text(rep)


def test_short_mae_uses_highs_and_short_stop_is_skipped_with_reason():
    idx = pd.bdate_range("2026-10-01", "2026-10-08")
    bars = pd.DataFrame({"Open": 100.0, "High": [110.0, 103.0, 106.0, 101.0, 101.0, 101.0],
                         "Low": 99.0, "Close": 100.0}, index=idx)
    assert pbr.max_adverse_excursion(bars, date(2026, 10, 1), date(2026, 10, 5), 100.0,
                                     side="SHORT") == pytest.approx(-0.06)
    assert pbr.max_adverse_excursion(bars, date(2026, 10, 1), date(2026, 10, 5), 100.0, whole_day=True,
                                     side="SHORT") == pytest.approx(-0.10)
    out = pbr.stop_breach(bars, date(2026, 10, 1), date(2026, 10, 5), 100.0, 120.0, 2.0, 2.5, side="SHORT")
    assert out["breached"] is None and out["stop_level"] is None and "short" in out["reason"]
    # The store records the POSITION side: "sell" closed row = short.
    row = {"trade_id": 1, "symbol": "AAA", "side": "sell", "entry_ts": "2026-10-01T14:00:00+00:00",
           "entry_price": 100.0, "exit_ts": "2026-10-05T15:00:00+00:00", "exit_price": 106.0,
           "close_reason": "risk_reduce", "realized_pnl_pct": -0.06}
    rep = pbr.build_report(closed=[row], open_rows=[], all_pipeline_closed=[row], bars_by_symbol={"AAA": bars},
                           backtest=None, start=date(2026, 9, 1), end=date(2026, 10, 31))
    t = rep["trades"][0]
    assert t["side"] == "SHORT" and t["return_gross"] == pytest.approx(-0.06)
    assert t["mae_before_exit"] == pytest.approx(-0.06) and t["gaps"] == []


def _stop_bars():
    """Flat 100 with ATR ~2 (bars ATR stop 95); closes stay above 96 until the last session."""
    idx = pd.bdate_range("2026-07-01", "2026-10-20")
    df = pd.DataFrame({"Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.0}, index=idx)
    return df


def test_stop_prefers_recorded_atr_and_shows_both():
    bars = _stop_bars()
    bars_atr = pbr.entry_atr_from_bars(bars, date(2026, 10, 1))
    bars.loc[pd.Timestamp("2026-10-08"), "Close"] = 92.0
    rec = pbr.stop_breach(bars, date(2026, 10, 1), date(2026, 10, 20), 100.0, 100.0, bars_atr, 2.5,
                          atr_recorded=4.0, close_reason="risk_reduce")
    assert rec["atr_source"] == "recorded" and rec["atr_used"] == 4.0
    assert rec["atr_bars"] == pytest.approx(bars_atr) and rec["atr_recorded"] == 4.0
    assert rec["stop_level"] == pytest.approx(90.0) and rec["breached"] is False   # 92 > 90
    bar = pbr.stop_breach(bars, date(2026, 10, 1), date(2026, 10, 20), 100.0, 100.0, bars_atr, 2.5,
                          close_reason="risk_reduce")
    assert bar["atr_source"] == "bars" and bar["breached"] is True and bar["first_breach_date"] == "2026-10-08"


def test_exit_only_breach_is_not_counted_for_signal_exit():
    bars = _stop_bars()
    bars.loc[pd.Timestamp("2026-10-12"), "Close"] = 88.0   # the exit session's own close
    sig = pbr.stop_breach(bars, date(2026, 10, 1), date(2026, 10, 12), 100.0, 88.0, 2.0, 2.5,
                          close_reason="risk_reduce")
    assert sig["breached"] is False and sig["exit_only_breach_ignored"] is True
    # Unknown reason: precedence cannot be assumed, the breach still counts.
    unk = pbr.stop_breach(bars, date(2026, 10, 1), date(2026, 10, 12), 100.0, 88.0, 2.0, 2.5,
                          close_reason="unavailable")
    assert unk["breached"] is True
    # An earlier close breach still counts for a signal exit (the stop would have fired first).
    bars.loc[pd.Timestamp("2026-10-08"), "Close"] = 90.0
    early = pbr.stop_breach(bars, date(2026, 10, 1), date(2026, 10, 12), 100.0, 88.0, 2.0, 2.5,
                            close_reason="risk_reduce")
    assert early["breached"] is True and early["first_breach_date"] == "2026-10-08"


def test_pre_first_stop_exit_miss_is_unknown_not_not_running():
    bars = _stop_bars()
    bars.loc[pd.Timestamp("2026-10-08"):, "Close"] = 90.0
    row = {"trade_id": 1, "symbol": "AAA", "side": "buy", "entry_ts": "2026-10-01T14:00:00+00:00",
           "entry_price": 100.0, "exit_ts": "2026-10-20T15:00:00+00:00", "exit_price": 90.0,
           "close_reason": "risk_reduce", "realized_pnl_pct": -0.1}
    later = {**row, "trade_id": 2, "exit_ts": "2026-11-23T15:00:00+00:00", "close_reason": "stop_atr"}
    rep = pbr.build_report(closed=[row], open_rows=[], all_pipeline_closed=[row, later],
                           bars_by_symbol={"AAA": bars}, backtest=None,
                           start=date(2026, 9, 1), end=date(2026, 10, 31))
    t = rep["trades"][0]
    assert "stop_not_applied" in t["gaps"] and t["stop"]["stop_rule_live"] is None
    txt = pbr.format_text(rep)
    assert "unknown whether stop was active" in txt and "not running" not in txt


def test_breakeven_accounts_for_zero_return_trades():
    s = pbr.return_stats([0.02, 0.04, -0.06, 0.0])
    assert s["zero_return_share"] == pytest.approx(0.25)
    assert s["payoff_ratio"] == pytest.approx(0.5)
    assert s["breakeven_win_rate"] == pytest.approx(0.75 / 1.5)
    assert pbr.return_stats([0.01, -0.01])["zero_return_share"] == 0.0
