"""Tests for scripts/feature_freeze_status.py (step 7 freeze progress)."""
from types import SimpleNamespace

import main_orchestrator
from scripts import feature_freeze_status as ffs


def _t(strategy_id, pnl):
    return {"strategy_id": strategy_id, "realized_pnl": pnl}


def test_constant_matches_the_executor():
    assert ffs.PIPELINE_STRATEGY_ID == main_orchestrator.PIPELINE_STRATEGY_ID


def test_only_pipeline_trades_count():
    closed = [_t("main_pipeline", 5.0), _t("Manual Trade", 100.0),
              _t("Delta Hedge", -3.0), _t("main_pipeline", -2.0)]
    s = ffs.summarize(closed, [])
    assert s["closed_pipeline_trades"] == 2
    assert s["win_rate"] == 0.5
    assert s["total_realized_pnl"] == 3.0
    assert s["freeze_can_end"] is False


def test_excluded_trade_is_not_counted_but_is_reported():
    spy_leak = {"trade_id": 2, "symbol": "SPY", "strategy_id": "main_pipeline", "realized_pnl": -4.87,
                "entry_ts": "2026-09-30 14:34:25.398092"}  # naive DB form == the UTC key
    closed = [spy_leak, _t("main_pipeline", 5.0), _t("main_pipeline", -2.0)]
    s = ffs.summarize(closed, [])
    assert s["closed_pipeline_trades"] == 2
    assert s["total_realized_pnl"] == 3.0  # the excluded P&L doesn't leak into totals
    assert s["win_rate"] == 0.5
    assert [(e["trade_id"], e["symbol"]) for e in s["excluded_pipeline_trades"]] == [(2, "SPY")]
    assert s["excluded_pipeline_trades"][0]["reason"]


def test_exclusion_needs_id_symbol_and_entry_time():
    # A fresh DB can reuse id 2 for another symbol or another SPY trade: still counted.
    base = {"trade_id": 2, "strategy_id": "main_pipeline", "realized_pnl": 1.0}
    others = [
        {**base, "symbol": "AAPL", "entry_ts": "2026-09-30T14:34:25.398092+00:00"},
        {**base, "symbol": "SPY", "entry_ts": "2026-09-30 14:00:00"},
        {**base, "symbol": "SPY"},  # no entry time: can't prove it's the excluded trade
    ]
    s = ffs.summarize(others, [])
    assert s["closed_pipeline_trades"] == 3
    assert s["excluded_pipeline_trades"] == []


def test_every_exclusion_has_a_reason():
    assert ffs.EXCLUDED_TRADES
    for (trade_id, symbol, entry_ts), reason in ffs.EXCLUDED_TRADES.items():
        assert isinstance(trade_id, int) and symbol == symbol.upper() and reason.strip()
        assert ffs._parse_ts(entry_ts) is not None


def test_threshold_reached():
    s = ffs.summarize([_t("main_pipeline", 1.0)] * 30, [])
    assert s["freeze_can_end"] is True


def test_empty_history_reports_nulls_not_zeros():
    s = ffs.summarize([], [])
    assert s["closed_pipeline_trades"] == 0
    assert s["win_rate"] is None and s["total_realized_pnl"] is None


def test_unmeasured_pnl_is_counted_but_excluded():
    s = ffs.summarize([_t("main_pipeline", None), _t("main_pipeline", 4.0)], [])
    assert s["closed_pipeline_trades"] == 2
    assert s["unmeasured_pnl_trades"] == 1
    assert s["win_rate"] == 1.0


def test_open_positions_filtered_to_pipeline():
    pos = [SimpleNamespace(symbol="AGNC", strategy_id="main_pipeline"),
           SimpleNamespace(symbol="ABR", strategy_id="Manual Trade")]
    assert ffs.summarize([], pos)["open_pipeline_positions"] == ["AGNC"]


def test_main_reads_open_positions_from_the_database_only(monkeypatch, capsys):
    """The status check must not mark positions over the network."""
    import data.paper_account_store as pas

    def _no_network(self):
        raise AssertionError("get_open_positions() marks prices over the network")

    monkeypatch.setattr(pas.PaperAccountStore, "get_open_positions", _no_network)
    monkeypatch.setattr(pas.PaperAccountStore, "get_full_closed_trades", lambda self, **kw: [])
    monkeypatch.setattr(pas.PaperAccountStore, "open_position_symbols", lambda self, sid: {"AGNC"})
    rc = ffs.main(["--json"])
    out = capsys.readouterr().out
    assert rc == 2
    assert '"AGNC"' in out


def test_unreadable_open_positions_are_unknown_not_none(monkeypatch, capsys):
    """A failed open-positions read must never read as 'no open positions'
    (CONSTRAINT #4): the list becomes null with a reason, the gate is unchanged,
    and the text report says 'unavailable', not 'none'."""
    import data.paper_account_store as pas

    def _boom(self, sid):
        raise RuntimeError("db locked")

    monkeypatch.setattr(pas.PaperAccountStore, "get_full_closed_trades", lambda self, **kw: [])
    monkeypatch.setattr(pas.PaperAccountStore, "open_position_symbols", _boom)
    s = ffs.collect_status()
    assert s["open_pipeline_positions"] is None
    assert "db locked" in s["open_positions_error"]
    assert s["freeze_can_end"] is False and s["closed_pipeline_trades"] == 0

    rc = ffs.main([])
    out = capsys.readouterr().out
    assert rc == 2
    assert "open pipeline positions: unavailable (RuntimeError: db locked)" in out
    assert "open pipeline positions: none" not in out


def test_readable_open_positions_carry_a_null_error(monkeypatch):
    import data.paper_account_store as pas

    monkeypatch.setattr(pas.PaperAccountStore, "get_full_closed_trades", lambda self, **kw: [])
    monkeypatch.setattr(pas.PaperAccountStore, "open_position_symbols", lambda self, sid: set())
    s = ffs.collect_status()
    assert s["open_pipeline_positions"] == [] and s["open_positions_error"] is None


# ---------------------------------------------------------------------------
# Trade-quality report (observability only; the gate must be unaffected)
# ---------------------------------------------------------------------------
import hashlib
import json
import sqlite3
from datetime import datetime, timezone

import pytest

_NOW = datetime(2026, 10, 5, 16, 0, tzinfo=timezone.utc)


def _is_option(sym):
    return " " in sym  # option symbols contain spaces


def _ct(hold=None, reason="flatten", entry=None, exit_=None, sym="SPY", sid="main_pipeline", pnl=1.0):
    return {"strategy_id": sid, "symbol": sym, "holding_period_days": hold,
            "close_reason": reason, "entry_ts": entry, "exit_ts": exit_, "realized_pnl": pnl}


def test_hold_stats_median_share_and_buckets():
    own = [_ct(0.5), _ct(0.9), _ct(1.0), _ct(3.0), _ct(7.0)]
    h = ffs.holding_period_stats(own)
    assert h["median_days"] == 1.0 and h["n_measured"] == 5
    assert h["share_under_1d"] == pytest.approx(2 / 5)
    assert h["buckets"] == {"<1d": 2, "1-3d": 1, "3-7d": 1, ">=7d": 1}


def test_hold_stats_fallback_to_timestamps_and_unmeasured_not_zero():
    own = [_ct(None, entry="2026-10-01T00:00:00+00:00", exit_="2026-10-02T12:00:00+00:00"),
           _ct(None),
           _ct(None, entry="2026-10-03T00:00:00+00:00", exit_="2026-10-02T00:00:00+00:00")]
    h = ffs.holding_period_stats(own)
    assert h["n_measured"] == 1 and h["n_unmeasured"] == 2
    assert h["median_days"] == pytest.approx(1.5)


def test_hold_stats_empty_is_none():
    h = ffs.holding_period_stats([])
    assert h["median_days"] is None and h["mean_days"] is None and h["share_under_1d"] is None


def test_close_reasons_missing_is_unavailable():
    c = ffs.close_reason_counts([_ct(reason="flatten"), _ct(reason="flatten"),
                                 _ct(reason=""), _ct(reason=None)])
    assert c == {"flatten": 2, "unavailable": 2}


def test_entry_dates_clump_et_boundary_and_missing():
    closed = [_ct(entry="2026-10-01T02:00:00+00:00")]  # 22:00 ET on 09-30
    opens = [{"entry_ts": datetime(2026, 9, 30, 14, 34)} for _ in range(8)] + [{"entry_ts": None}]
    e = ffs.entry_date_stats(closed, opens)
    assert e["distinct_entry_dates"] == 1  # both land on 2026-09-30 ET
    assert e["max_entries_single_date"] == 9 and e["n_entries_without_ts"] == 1
    assert e["max_single_date_share"] == 1.0
    assert ffs.entry_date_stats([], [])["distinct_entry_dates"] is None


def _rows(*specs):
    return [{"symbol": s, "qty": q, "avg_entry_price": a, "entry_ts": datetime(2026, 10, 1, 16, 0)}
            for s, q, a in specs]


def test_marking_long_short_missing_and_option():
    rows = _rows(("AAA", 10, 10.0), ("BBB", -10, 10.0), ("CCC", 5, 10.0),
                 ("DDD 2026-12-18 $5 C", 1, 1.0))
    marks = {"AAA": {"price": 11.0, "date": "2026-10-02"},
             "BBB": {"price": 9.0, "date": "2026-10-02"},
             "DDD 2026-12-18 $5 C": {"price": 2.0, "date": "2026-10-02"}}
    out = {p["symbol"]: p for p in ffs.mark_open_positions(
        rows, marks, now=_NOW, is_option=_is_option, sectors={"AAA": "Energy"}, source="stored_close")}
    assert out["AAA"]["unrealized_pnl"] == pytest.approx(10.0)
    assert out["AAA"]["unrealized_pnl_pct"] == pytest.approx(0.10)
    assert out["BBB"]["unrealized_pnl"] == pytest.approx(10.0)  # short gains when price falls
    assert out["CCC"]["unrealized_pnl"] is None and out["CCC"]["mark_source"] == "unavailable"
    assert out["DDD 2026-12-18 $5 C"]["mark_price"] is None  # options never marked
    assert out["AAA"]["mark_age_days"] == 3 and out["AAA"]["days_held"] == pytest.approx(4.0)
    assert out["BBB"]["sector"] == "unavailable"
    summ = ffs.open_summary(list(out.values()))
    assert summ["n_marked"] == 2 and summ["n_unmarked"] == 2
    assert summ["total_unrealized_pnl"] == pytest.approx(20.0)


def test_unmarked_everywhere_gives_none_not_zero():
    out = ffs.mark_open_positions(_rows(("AAA", 1, 5.0)), {}, now=_NOW, is_option=_is_option,
                                  sectors={}, source="stored_close")
    assert out[0]["unrealized_pnl"] is None
    assert ffs.open_summary(out)["total_unrealized_pnl"] is None


def test_sector_concentration_shares_and_unknown():
    marked = ffs.mark_open_positions(
        _rows(("A", 10, 10.0), ("B", 10, 10.0), ("C", 20, 10.0), ("D", 1, 1.0)), {}, now=_NOW,
        is_option=_is_option, sectors={"A": "RE", "B": "RE", "C": "Energy"}, source="stored_close")
    sc = ffs.sector_concentration(marked, [_ct(sym="A"), _ct(sym="Z")], {"A": "RE"})
    assert sc["by_sector"]["RE"]["share"] == pytest.approx(0.5)
    assert sc["n_unknown_sector"] == 1
    assert sc["closed_trades_by_sector"] == {"RE": 1, "unavailable": 1}
    none = ffs.sector_concentration([], [], {})
    assert none["top_sector"] is None and none["top_sector_share"] is None


def _make_db(path, n_closed):
    c = sqlite3.connect(path)
    c.executescript("""
    CREATE TABLE paper_positions (symbol TEXT, strategy_id TEXT, pilot_id TEXT, experiment_arm TEXT,
        qty REAL, avg_entry_price REAL, entry_ts TEXT, entry_snapshot_id TEXT,
        PRIMARY KEY (symbol, strategy_id));
    CREATE TABLE paper_closed_trades (trade_id INTEGER PRIMARY KEY AUTOINCREMENT, strategy_id TEXT,
        pilot_id TEXT, experiment_arm TEXT, symbol TEXT, side TEXT, qty REAL, entry_ts TEXT,
        entry_price REAL, exit_ts TEXT, exit_price REAL, commission REAL, realized_pnl REAL,
        realized_pnl_pct REAL, holding_period_days REAL, close_reason TEXT, leg_group_id TEXT,
        entry_snapshot_id TEXT, bridge_status TEXT, bridged_trade_id INTEGER, bridge_error TEXT,
        bridged_at TEXT);
    CREATE TABLE price_bars (symbol TEXT, date TEXT, close REAL, PRIMARY KEY (symbol, date));
    CREATE TABLE fundamentals_history (symbol TEXT, as_of TEXT, raw_json TEXT,
        PRIMARY KEY (symbol, as_of));
    """)
    c.execute("INSERT INTO paper_positions VALUES ('ARR','main_pipeline',NULL,NULL,10,10.0,"
              "'2026-10-01 14:00:00.000000',NULL)")
    c.execute("INSERT INTO paper_positions VALUES ('ABR','Manual Trade',NULL,NULL,5,5.0,NULL,NULL)")
    for _ in range(n_closed):
        c.execute("INSERT INTO paper_closed_trades (strategy_id,symbol,side,qty,entry_ts,entry_price,"
                  "exit_ts,exit_price,commission,realized_pnl,holding_period_days,close_reason,"
                  "bridge_status) VALUES ('main_pipeline','SPY','long',1,'2026-09-30 14:00:00',1,"
                  "'2026-10-01 14:00:00',1,0,1.0,1.0,'flatten','not_attempted')")
    c.execute("INSERT INTO price_bars VALUES ('ARR','2026-10-02',11.0)")
    c.execute("INSERT INTO fundamentals_history VALUES ('ARR','2026-10-05','{\"sector\": \"Real Estate\"}')")
    c.commit()
    c.close()


def _point_store_at_tmp_db(monkeypatch, tmp_path, n_closed=2):
    import data.paper_account_store as pas
    db = tmp_path / "t.db"
    _make_db(str(db), n_closed)
    real_init = pas.PaperAccountStore.__init__
    monkeypatch.setattr(
        pas.PaperAccountStore, "__init__",
        lambda self, db_url=None, *, readonly=False: real_init(self, f"sqlite:///{db}", readonly=True))
    return db


def _boom(*a, **k):
    raise AssertionError("network / marking path must not be used")


def test_main_quality_offline_json_reads_stored_close_and_is_read_only(monkeypatch, tmp_path, capsys):
    import data.historical_store as hs
    import data.paper_account_store as pas
    import pilots.price_provider as pp
    monkeypatch.setattr(pas.PaperAccountStore, "get_open_positions", _boom)
    monkeypatch.setattr(pp, "get_latest_prices", _boom)
    monkeypatch.setattr(hs.HistoricalStore, "get_bars", _boom)
    db = _point_store_at_tmp_db(monkeypatch, tmp_path)
    before = hashlib.sha256(db.read_bytes()).hexdigest()
    rc = ffs.main(["--json"])
    out = json.loads(capsys.readouterr().out)
    assert hashlib.sha256(db.read_bytes()).hexdigest() == before
    assert rc == 2 and out["closed_pipeline_trades"] == 2
    q = out["quality"]
    assert [p["symbol"] for p in q["open_positions"]] == ["ARR"]  # Manual Trade row excluded
    assert q["open_positions"][0]["unrealized_pnl"] == pytest.approx(10.0)
    assert q["open_positions"][0]["sector"] == "Real Estate"
    assert q["mark_source"] == "stored_close"
    for k in ("closed_pipeline_trades", "min_trades", "target_trades", "freeze_can_end", "win_rate",
              "total_realized_pnl", "unmeasured_pnl_trades", "open_pipeline_positions"):
        assert k in out


def test_main_text_output_has_quality_section(monkeypatch, tmp_path, capsys):
    _point_store_at_tmp_db(monkeypatch, tmp_path)
    ffs.main([])
    text = capsys.readouterr().out
    assert "Trade quality" in text and "ARR" in text and "Real Estate" in text


@pytest.mark.parametrize("n_closed,expected_rc", [(2, 2), (30, 0)])
def test_gate_exit_code_unaffected_by_quality_failure(monkeypatch, tmp_path, capsys, n_closed, expected_rc):
    _point_store_at_tmp_db(monkeypatch, tmp_path, n_closed)
    ok_rc = ffs.main(["--json"])
    ok = json.loads(capsys.readouterr().out)

    def _raise(*a, **k):
        raise RuntimeError("x")

    monkeypatch.setattr(ffs, "collect_quality", _raise)
    bad_rc = ffs.main(["--json"])
    bad = json.loads(capsys.readouterr().out)
    assert ok_rc == bad_rc == expected_rc
    assert "RuntimeError" in bad["quality"]["error"]
    # kelly_pace carries the call time (window_end), so it differs run to run;
    # it is covered by tests/test_kelly_pace.py.
    assert ({k: v for k, v in ok.items() if k not in ("quality", "kelly_pace")}
            == {k: v for k, v in bad.items() if k not in ("quality", "kelly_pace")})


def test_live_quotes_opt_in_missing_symbol_is_none_not_cost_basis(monkeypatch, tmp_path, capsys):
    import pilots.price_provider as pp
    monkeypatch.setattr(pp, "get_latest_prices", lambda syms: {})
    _point_store_at_tmp_db(monkeypatch, tmp_path)
    ffs.main(["--json", "--live-quotes"])
    q = json.loads(capsys.readouterr().out)["quality"]
    assert q["mark_source"] == "live_quote"
    assert q["open_positions"][0]["unrealized_pnl"] is None
    assert q["open_summary"]["total_unrealized_pnl"] is None


# --- entry score / pre-entry run-up report ---------------------------------

def _runup_db(tmp_path, *, n_pre=61, post_close=500.0):
    """Tmp DB: AAA closed trade (entry 2026-10-09 ET) with n_pre pre-entry bars."""
    from datetime import date, timedelta
    from sqlalchemy import create_engine
    tmp_path.mkdir(parents=True, exist_ok=True)
    db = tmp_path / "ru.db"
    _make_db(str(db), 0)
    c = sqlite3.connect(db)
    c.execute("DELETE FROM paper_positions")
    c.executescript("CREATE TABLE paper_entry_snapshots (snapshot_id TEXT PRIMARY KEY, signal_score REAL);")
    end = date(2026, 10, 8)  # last pre-entry bar; close = 100 + i, oldest first
    for i in range(n_pre):
        d = end - timedelta(days=n_pre - 1 - i)
        c.execute("INSERT INTO price_bars VALUES ('AAA', ?, ?)", (d.isoformat(), 100.0 + i))
    c.execute("INSERT INTO price_bars VALUES ('AAA','2026-10-09',?)", (post_close,))
    c.execute("INSERT INTO price_bars VALUES ('AAA','2026-10-12',?)", (post_close,))
    c.execute("INSERT INTO paper_entry_snapshots VALUES ('s1', 95.0)")
    c.execute("ALTER TABLE paper_closed_trades ADD COLUMN exit_context_json TEXT")
    c.execute("INSERT INTO paper_closed_trades (strategy_id,symbol,side,qty,entry_ts,entry_price,exit_ts,"
              "exit_price,commission,realized_pnl,holding_period_days,close_reason,entry_snapshot_id,"
              "bridge_status) VALUES ('main_pipeline','AAA','long',1,'2026-10-09 14:00:00',100,"
              "'2026-10-12 14:00:00',90,0,-10,3,'stop_atr','s1','not_attempted')")
    c.commit()
    c.close()
    return create_engine(f"sqlite:///{db}")


def test_runup_uses_only_pre_entry_bars_and_post_bar_perturbation_is_invisible(tmp_path):
    a = ffs._read_pre_entry_runups(_runup_db(tmp_path / "a"), "AAA", "2026-10-09")
    # newest pre-entry close 160 (i=60); 20 bars earlier 140; 60 earlier 100
    assert a[20] == pytest.approx(160 / 140 - 1)
    assert a[60] == pytest.approx(160 / 100 - 1)
    b = ffs._read_pre_entry_runups(_runup_db(tmp_path / "b", post_close=9999.0), "AAA", "2026-10-09")
    assert b == a  # future bar mutated, past run-up bit-identical


def test_missing_or_short_bars_give_none_not_zero(tmp_path):
    eng = _runup_db(tmp_path, n_pre=30)
    r = ffs._read_pre_entry_runups(eng, "AAA", "2026-10-09")
    assert r[20] is not None and r[60] is None
    assert ffs._read_pre_entry_runups(eng, "CCC", "2026-10-09") == {20: None, 60: None}
    assert ffs._read_pre_entry_runups(eng, "AAA", None) == {20: None, 60: None}


def test_correlation_requires_five_pairs():
    assert ffs._pearson([1, 2, 3, 4], [1, 2, 3, 4]) == {
        "n": 4, "correlation": None, "reason": "n=4 < 5 paired observations"}
    ok = ffs._pearson([1, 2, 3, 4, 5], [2, 4, 6, 8, 10])
    assert ok["correlation"] == pytest.approx(1.0) and ok["n"] == 5
    assert ffs._pearson([1, 1, 1, 1, 1], [1, 2, 3, 4, 5])["correlation"] is None


def _synthetic_entry_report(n=6):
    closed, scores = [], {}
    for i in range(n):  # higher score -> worse result, all entered on the same ET day
        closed.append({"symbol": f"S{i}", "side": "LONG", "entry_ts": "2026-10-09T14:00:00+00:00",
                       "entry_price": 100.0, "exit_price": 100.0 - 5 * i, "entry_snapshot_id": f"s{i}",
                       "close_reason": "stop_atr" if i % 2 else "signal_risk_reduce"})
        scores[f"s{i}"] = 70.0 + 6 * i  # 70, 76, 82, 88, 94, 100
    return ffs.build_entry_runup(closed, [], [], scores,
                                 lambda sym, d: {20: 0.01 * int(sym[1:]), 60: None})


def test_entry_report_correlations_split_clustering_and_exit_mix():
    e = _synthetic_entry_report()
    assert e["correlation_result_vs_score"]["correlation"] == pytest.approx(-1.0)
    assert e["correlation_result_vs_runup_20d"]["n"] == 6
    c60 = e["correlation_result_vs_runup_60d"]
    assert c60["correlation"] is None and c60["n"] == 0  # unmeasured run-up: unavailable, not 0
    hi, lo = e["mean_result_score_ge_cutoff"], e["mean_result_score_lt_cutoff"]
    assert (hi["n"], lo["n"]) == (2, 4)
    assert hi["mean"] == pytest.approx(-0.225)  # i=4,5 -> -20%, -25%
    assert lo["mean"] == pytest.approx(-0.075)  # i=0..3 -> 0, -5, -10, -15%
    cl = e["entry_clustering"]
    assert cl["distinct_entry_dates"] == 1 and cl["max_entries_single_date"] == 6
    assert cl["max_single_date_share"] == 1.0
    assert e["exit_mix"] == {"signal_risk_reduce": 3, "stop_atr": 3}
    assert all(t["result_basis"] == "realized" for t in e["trades"])


def test_open_positions_use_unrealized_and_missing_stays_none():
    open_rows = [{"symbol": "O1", "entry_ts": "2026-10-09T14:00:00+00:00", "entry_snapshot_id": "o1"},
                 {"symbol": "O2", "entry_ts": "2026-10-10T14:00:00+00:00", "entry_snapshot_id": None}]
    marked = [{"unrealized_pnl_pct": -0.1}, {"unrealized_pnl_pct": None}]
    e = ffs.build_entry_runup([], open_rows, marked, {"o1": 95.0}, lambda s, d: {20: None, 60: None})
    t1, t2 = e["trades"]
    assert t1["result_basis"] == "unrealized" and t1["result_pct"] == -0.1 and t1["entry_score"] == 95.0
    assert t2["result_pct"] is None and t2["entry_score"] is None
    assert e["entry_clustering"]["distinct_entry_dates"] == 2
    assert e["exit_mix"] == {}


def test_main_json_and_text_include_entry_runup_from_real_db(monkeypatch, tmp_path, capsys):
    import data.paper_account_store as pas
    _runup_db(tmp_path)
    db = tmp_path / "ru.db"
    real_init = pas.PaperAccountStore.__init__
    monkeypatch.setattr(
        pas.PaperAccountStore, "__init__",
        lambda self, db_url=None, *, readonly=False: real_init(self, f"sqlite:///{db}", readonly=True))
    ffs.main(["--json"])
    out = json.loads(capsys.readouterr().out)
    e = out["quality"]["entry_runup"]
    assert e["n_trades"] == 1 and e["trades"][0]["symbol"] == "AAA"
    assert e["trades"][0]["entry_score"] == 95.0
    assert e["trades"][0]["runup_20d"] == pytest.approx(160 / 140 - 1)
    assert e["trades"][0]["result_pct"] == pytest.approx(-0.10)
    assert e["exit_mix"] == {"stop_atr": 1}
    assert e["correlation_result_vs_score"]["correlation"] is None  # n=1 < 5
    assert "close_reasons" in out["quality"]  # existing keys untouched
    ffs.main([])
    assert "Entry score and pre-entry run-up" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Entry-cost disclosure (2026-11-23): realized P&L before #1194 is gross of
# entry costs; that is reported, never estimated into the total.
# ---------------------------------------------------------------------------

_PRE = "2026-11-02 14:43:50.000000"   # before ENTRY_FEES_RECORDED_SINCE
_POST = "2026-11-20 15:00:00.000000"  # after it


def _closed(entry_ts, pnl=1.0):
    return {"strategy_id": "main_pipeline", "symbol": "AAA", "entry_ts": entry_ts, "realized_pnl": pnl}


def test_pre_migration_closes_are_flagged_gross_of_entry_costs():
    s = ffs.summarize([_closed(_PRE), _closed(None), _closed(_POST)], [])
    assert s["entry_costs_unrecorded"] == 2  # pre-cutoff + unknown entry time
    assert s["pnl_basis"].startswith("mixed: 2 of 3")
    assert s["total_realized_pnl"] == 3.0  # never adjusted by an estimate


def test_all_post_migration_closes_are_net():
    s = ffs.summarize([_closed(_POST)], [])
    assert s["entry_costs_unrecorded"] == 0
    assert s["pnl_basis"] == "net of entry and exit costs"


def test_no_closes_basis_is_explicit():
    s = ffs.summarize([], [])
    assert s["entry_costs_unrecorded"] == 0 and s["pnl_basis"] == "no counted closes"


def _fee_db(path, rows, with_fee_col=True):
    c = sqlite3.connect(path)
    fee = ", entry_fees REAL DEFAULT 0.0" if with_fee_col else ""
    c.execute(f"CREATE TABLE paper_positions (symbol TEXT, strategy_id TEXT, qty REAL, "
              f"avg_entry_price REAL, entry_ts TEXT{fee})")
    for r in rows:
        if with_fee_col:
            c.execute("INSERT INTO paper_positions VALUES (?,?,?,?,?,?)", r)
        else:
            c.execute("INSERT INTO paper_positions VALUES (?,?,?,?,?)", r[:5])
    c.commit()
    c.close()


def _engine_store(path):
    from sqlalchemy import create_engine
    return SimpleNamespace(engine=create_engine(f"sqlite:///{path}"))


def test_open_pre_migration_position_with_zero_or_null_fees_is_flagged(tmp_path):
    db = str(tmp_path / "f.db")
    _fee_db(db, [
        ("SHEL", "main_pipeline", 84.5, 106.1, _PRE, 0.0),    # pre-migration, 0.0 -> flagged
        ("NEW0", "main_pipeline", 10.0, 50.0, _POST, None),   # NULL fees -> flagged
        ("NEW1", "main_pipeline", 10.0, 50.0, _POST, 0.0),    # 0.0 fees -> flagged
        ("NEW2", "main_pipeline", 10.0, 50.0, _POST, 0.42),   # recorded -> not flagged
        ("MAN", "Manual Trade", 5.0, 5.0, _PRE, 0.0),         # not pipeline
        ("FLAT", "main_pipeline", 0.0, 5.0, _PRE, 0.0),       # closed out
    ])
    assert ffs.read_open_entry_costs_unrecorded(_engine_store(db)) == 3


def test_open_positions_on_unmigrated_db_are_all_flagged(tmp_path):
    db = str(tmp_path / "g.db")
    _fee_db(db, [("XOM", "main_pipeline", 29.6, 169.8, _POST, None)], with_fee_col=False)
    assert ffs.read_open_entry_costs_unrecorded(_engine_store(db)) == 1


def test_open_entry_costs_unreadable_is_none_not_zero():
    class _Broken:
        @property
        def engine(self):
            raise RuntimeError("db gone")
    assert ffs.read_open_entry_costs_unrecorded(_Broken()) is None


def test_main_reports_gross_basis_in_text_and_json(monkeypatch, tmp_path, capsys):
    _point_store_at_tmp_db(monkeypatch, tmp_path)  # 2 closes entered 2026-09-30, 1 open ARR
    rc = ffs.main(["--json"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert out["entry_costs_unrecorded"] == 2
    assert out["entry_costs_unrecorded_open"] == 1  # no entry_fees column in that DB
    assert "gross of entry costs" in out["pnl_basis"]
    ffs.main([])
    text = capsys.readouterr().out
    assert "gross of entry costs for 2 of 2 closes" in text
    assert "1 open pipeline position(s) have no recorded entry costs" in text


# ---------------------------------------------------------------------------
# Independent bets: session-clustered statistics (informational only)
# ---------------------------------------------------------------------------

def _session_trades(sessions, seed=0, shock_sd=0.05, noise_sd=0.005):
    """Closed pipeline trades; ``sessions`` maps ET date -> trade count. Each
    session shares one return shock (clustered when shock_sd >> noise_sd)."""
    import numpy as np
    rng = np.random.default_rng(seed)
    out = []
    for day, k in sessions.items():
        shock = rng.normal(-0.02, shock_sd)
        for _ in range(k):
            r = shock + rng.normal(0.0, noise_sd)
            out.append({"strategy_id": "main_pipeline", "symbol": "SPY", "side": "LONG",
                        "entry_ts": f"{day}T15:00:00+00:00", "entry_price": 100.0,
                        "exit_price": 100.0 * (1.0 + r), "realized_pnl": r})
    return out


_LIVE_SHAPE = {"2026-09-30": 8, "2026-10-01": 1, "2026-10-09": 15, "2026-11-02": 8, "2026-11-24": 1}


def test_independence_clustered_sessions_shrink_effective_n():
    ind = ffs.independence_stats(_session_trades(_LIVE_SHAPE), n_bootstraps=2000)
    assert ind["n_trades"] == 33 and ind["n_clusters"] == 5
    assert ind["trades_per_cluster"]["2026-10-09"] == 15
    assert ind["top3_cluster_share"] == pytest.approx(31 / 33)
    # 5 < 10 sessions: no design effect / effective n (noise), but the
    # session-resampled interval stays and is wider than the trade-resampled one.
    assert ind["design_effect"] is None and ind["effective_n"] is None
    assert ind["design_effect_ci"] is None and ind["effective_n_ci"] is None
    assert "too few sessions to estimate" in ind["reasons"]["design_effect"]
    ci_iid, ci_cl = ind["mean_ci_iid"], ind["mean_ci_cluster"]
    assert (ci_cl["high"] - ci_cl["low"]) > (ci_iid["high"] - ci_iid["low"])
    assert any("unreliable" in n for n in ind["notes"])  # 5 < 10 sessions
    text = "\n".join(ffs.format_independence(ind))
    assert "Design effect / effective n: n/a [too few sessions to estimate" in text
    assert "upper bound" in text  # the overlap caveat is always printed
    assert ind["kelly"]["iid"] is not None and ind["kelly"]["cluster"] is not None
    assert ind["cluster_unit"].startswith("entry session")


def test_independence_unclustered_design_effect_near_one():
    sessions = {f"2026-10-{d:02d}": 3 for d in range(1, 21)}
    ind = ffs.independence_stats(_session_trades(sessions, shock_sd=0.0, noise_sd=0.05),
                                 n_bootstraps=2000)
    assert 0.4 < ind["design_effect"] < 1.8
    assert ind["effective_n"] <= 60
    assert ind["design_effect_ci"]["low"] <= ind["design_effect"] <= ind["design_effect_ci"]["high"]
    assert not any("unreliable" in n for n in ind["notes"])
    text = "\n".join(ffs.format_independence(ind))
    assert "95% CI" in text and "of 60, an upper bound" in text
    assert "overlap other sessions' holds" in text


def test_independence_one_session_is_none_with_reason():
    ind = ffs.independence_stats(_session_trades({"2026-10-09": 6}), n_bootstraps=500)
    assert ind["mean_ci_cluster"] is None and ind["design_effect"] is None
    assert "at least 2" in ind["reasons"]["cluster"]
    text = "\n".join(ffs.format_independence(ind))
    assert "resampling sessions n/a" in text and "at least 2" in text


def test_independence_is_deterministic():
    t = _session_trades(_LIVE_SHAPE)
    assert ffs.independence_stats(t, n_bootstraps=1000) == ffs.independence_stats(t, n_bootstraps=1000)


def test_independence_et_session_and_missing_entry_ts():
    t = _session_trades({"2026-10-01": 2})
    t[0]["entry_ts"] = "2026-10-01T02:00:00+00:00"  # 22:00 ET on 09-30: its own session
    t[1]["entry_ts"] = None
    ind = ffs.independence_stats(t + _session_trades({"2026-10-02": 2}), n_bootstraps=500)
    assert set(ind["trades_per_cluster"]) == {"2026-09-30", "2026-10-02"}
    assert ind["n_without_return_or_session"] == 1


def test_independence_failure_is_an_error_block_not_a_crash(monkeypatch):
    import validation.cluster_bootstrap as cb

    def _raise(*a, **k):
        raise RuntimeError("boom")

    monkeypatch.setattr(cb, "cluster_bootstrap_stats", _raise)
    ind = ffs.independence_stats(_session_trades(_LIVE_SHAPE))
    assert "boom" in ind["error"]
    assert ffs.format_independence(ind) == ["  Independent bets: unavailable (RuntimeError: boom)"]


def test_main_prints_independence_and_bootstraps_flag(monkeypatch, tmp_path, capsys):
    _point_store_at_tmp_db(monkeypatch, tmp_path, n_closed=2)
    rc = ffs.main(["--json", "--bootstraps", "300"])
    out = json.loads(capsys.readouterr().out)
    assert rc == 2
    assert out["quality"]["independence"]["n_bootstraps"] == 300
    ffs.main(["--bootstraps", "300"])
    text = capsys.readouterr().out
    assert "Independent bets" in text and "Design effect" in text
