"""Tests for observability/trade_postmortem.py.

Fixture data only: a temp SQLite paper ledger (explicit ``db_url``), fixture
history snapshots and a fixture daemon log under ``tmp_path``. No network, no
real DB. Honesty cases: empty ledger, no entry snapshot, no exit context,
missing history/log, ambiguous MFE join, a snapshot written after the event
(never used), and the freeze-script exclusion (labelled, never aggregated).
"""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path

import pytest

from observability import trade_postmortem as tp


# ---------------------------------------------------------------------------
# Fixture builders
# ---------------------------------------------------------------------------

def _naive(iso: str) -> datetime:
    return datetime.fromisoformat(iso).astimezone(timezone.utc).replace(tzinfo=None)


def _make_db(tmp_path: Path, trades, snapshots=()) -> str:
    from data.paper_account_store import (PaperAccountStore, PaperClosedTrade,
                                          PaperEntrySnapshot, session_scope)
    url = f"sqlite:///{tmp_path / 'ledger.db'}"
    store = PaperAccountStore(url)  # write mode only to build the fixture
    with session_scope(store.Session) as s:
        for snap in snapshots:
            s.add(PaperEntrySnapshot(**snap))
        for t in trades:
            s.add(PaperClosedTrade(**t))
    store.engine.dispose()
    return url


def _trade(trade_id, symbol, entry, exit_, pnl, *, entry_price=10.0, exit_price=None,
           reason="signal_risk_reduce", snapshot_id=None, exit_ctx=None, strategy="main_pipeline",
           pct=None, bridge="bridged"):
    return dict(trade_id=trade_id, strategy_id=strategy, symbol=symbol, side="long", qty=10.0,
                entry_ts=_naive(entry), entry_price=entry_price, exit_ts=_naive(exit_),
                exit_price=exit_price if exit_price is not None else entry_price + pnl / 10.0,
                commission=0.5, realized_pnl=pnl, realized_pnl_pct=pct, holding_period_days=None,
                close_reason=reason, entry_snapshot_id=snapshot_id,
                exit_context_json=json.dumps(exit_ctx) if exit_ctx else None,
                bridge_status=bridge)


def _snap(snapshot_id, symbol, entry, *, score=90.0, macro="RISK ON", prob=0.99):
    ki = {"action_signal": "STRONG BUY", "score": score, "macro_status": macro,
          "hmm_risk_on_probability": prob, "kelly_target_pre_regime": 0.03,
          "kelly_target_post_regime": 0.029, "price_at_decision": 10.1,
          "score_components": {"aroon_trend": 15.0, "rsi_extremes": -20.0, "multifactor": 0.0}}
    return dict(snapshot_id=snapshot_id, symbol=symbol, strategy_id="main_pipeline",
                entry_ts=_naive(entry), entry_price=10.0, side="long", qty=10.0,
                signal_score=score, macro_regime=macro, key_indicators_json=json.dumps(ki),
                decision_rationale="Trend: Uptrend")


def _write_snapshot(history: Path, stamp: str, state: str, prob=None, signals=()):
    history.mkdir(parents=True, exist_ok=True)
    (history / f"state_snapshot_{stamp}.json").write_text(json.dumps({
        "timestamp": stamp, "hmm_regime_state": state, "hmm_risk_on_probability": prob,
        "market_regime": "NEUTRAL", "macro_kill_switch": False, "signals": list(signals)}))


def _ptev(price, entry_date, exit_date, mfe, mae, symbol=None, side=None, bars=None):
    payload = {"metric": "post_trade_evaluation"}
    if symbol is not None:  # records logged before the symbol was added have no key
        payload["symbol"] = symbol
    payload.update({"trade_entry_price": price, "entry_date": entry_date,
                    "exit_date": exit_date, "mfe": mfe, "mae": mae, "edge_ratio": None,
                    "std_dev_returns": 0.01})
    if side is not None:  # records logged before side-aware excursions have no key
        payload["side"] = side
    if bars is not None:  # records logged before the calendar-day window have no key
        payload["bars"] = bars
    return "2026-11-16 12:33:57  INFO      QuantTelemetry — " + json.dumps(payload) + "\n"


@pytest.fixture
def world(tmp_path):
    out = tmp_path / "output"
    logs = tmp_path / "logs"
    logs.mkdir()
    trades = [
        # excluded by scripts/feature_freeze_status.py::EXCLUDED_TRADES (id, symbol, entry ts)
        _trade(2, "SPY", "2026-09-30T14:34:25.398092+00:00", "2026-10-01T13:34:27+00:00", -4.87,
               reason="flatten"),
        _trade(5, "AGNC", "2026-09-30T14:34:23+00:00", "2026-10-09T15:01:05+00:00", -69.77,
               entry_price=7.0, bridge="not_attempted"),
        _trade(10, "LITE", "2026-10-09T15:01:09+00:00", "2026-10-15T14:22:20+00:00", -291.78,
               entry_price=1103.0, snapshot_id="s-lite", pct=-0.256,
               exit_ctx={"exit_signal": "RISK REDUCE", "score": 20.0, "price_at_decision": 900.0,
                         "macro_status": "NEUTRAL", "hmm_risk_on_probability": 0.0},
               exit_price=831.0),
        _trade(11, "AMAT", "2026-10-09T15:01:08+00:00", "2026-10-15T18:28:24+00:00", -329.86,
               entry_price=200.0, snapshot_id="s-amat"),
        _trade(19, "CGBD", "2026-11-02T14:43:49+00:00", "2026-11-06T14:57:37+00:00", 117.81,
               entry_price=13.22, snapshot_id="s-cgbd", pct=0.03),
        # same entry price and dates as CGBD, different symbol
        _trade(20, "MFIN", "2026-11-02T14:43:51+00:00", "2026-11-06T14:57:38+00:00", 149.79,
               entry_price=13.22),
        _trade(30, "ABC", "2026-11-02T14:43:49+00:00", "2026-11-06T14:57:37+00:00", 50.0,
               strategy="Manual Trade"),
    ]
    snaps = [_snap("s-lite", "LITE", "2026-10-09T15:01:09+00:00", score=97.0),
             _snap("s-amat", "AMAT", "2026-10-09T15:01:08+00:00", score=95.0),
             _snap("s-cgbd", "CGBD", "2026-11-02T14:43:49+00:00", score=60.0, prob=0.88)]
    url = _make_db(tmp_path, trades, snaps)
    hist = out / "history"
    _write_snapshot(hist, "20261009T140000Z", "bull", 1.0,
                    signals=[{"symbol": "LITE", "action": "STRONG BUY", "score": 97}])
    # Written AFTER the LITE entry: must never be used for the entry regime.
    _write_snapshot(hist, "20261009T160000Z", "bear")
    _write_snapshot(hist, "20261015T120000Z", "sideways")
    _write_snapshot(hist, "20261102T140000Z", "bull")
    (logs / "investyo.log").write_text(
        "2026-11-16 12:00:00  INFO      QuantTelemetry — unrelated line\n"
        + _ptev(13.22, "2026-11-02", "2026-11-06", 0.086, 0.02, "CGBD")
        + _ptev(13.22, "2026-11-02", "2026-11-06", 0.086, 0.02, "CGBD")  # same payload next cycle
        # another symbol with CGBD's price and dates: must match neither CGBD nor MFIN
        + _ptev(13.22, "2026-11-02", "2026-11-06", 0.5, 0.0, "XYZ")
        # two DIFFERENT payloads for the AMAT key -> ambiguous
        + _ptev(200.0, "2026-10-09", "2026-10-15", 0.01, 0.17, "AMAT")
        + _ptev(200.0, "2026-10-09", "2026-10-15", 0.05, 0.10, "AMAT")
        # a pre-symbol record for LITE's key: never matched
        + _ptev(1103.0, "2026-10-09", "2026-10-15", 0.02, 0.3)
        # a symbol-labelled AGNC record: AGNC is not bridged, so still unavailable
        + _ptev(7.0, "2026-09-30", "2026-10-09", 0.01, 0.07, "AGNC")
        + "2026-11-16 12:00:01  INFO      QuantTelemetry — {\"metric\": \"post_trade_evaluation\", broken\n")
    return {"url": url, "out": out, "logs": logs}


def _collect(world, **kw):
    return tp.collect(db_url=world["url"], output_dir=world["out"], log_dir=world["logs"], **kw)


def _by_id(report):
    return {t["trade_id"]: t for t in report["trades"]}


# ---------------------------------------------------------------------------
# End-to-end against the fixture ledger
# ---------------------------------------------------------------------------

def test_scope_and_exclusion_is_labelled_not_aggregated(world):
    r = _collect(world)
    ids = _by_id(r)
    assert set(ids) == {2, 5, 10, 11, 19, 20}  # Manual Trade row out of the main_pipeline scope
    assert ids[2]["excluded"] is True and "benchmark" in ids[2]["exclusion_reason"]
    agg = r["aggregate"]
    assert agg["overall"]["n"] == 5
    assert agg["overall"]["total_pnl"] == pytest.approx(
        -69.77 - 291.78 - 329.86 + 117.81 + 149.79)
    assert [e["trade_id"] for e in agg["excluded_trades"]] == [2]
    assert "flatten" not in agg["by_close_reason"]  # the only flatten row is the excluded one


def test_strategy_all_includes_other_strategies(world):
    r = _collect(world, strategy="all")
    assert 30 in _by_id(r)


def test_entry_decision_exit_decision_and_fill_vs_decision(world):
    t = _by_id(_collect(world, trade_id=10))[10]
    ent, ext = t["entry_decision"], t["exit_decision"]
    assert ent["status"] == "ok" and ent["score"] == 97.0
    assert ent["score_components"]["aroon_trend"] == 15.0
    assert ext["exit_signal"] == "RISK REDUCE"
    assert ext["exit_fill_vs_decision_pct"] == pytest.approx((831.0 - 900.0) / 900.0)
    assert t["regime"]["at_entry_decision"]["macro_status"] == "RISK ON"
    assert t["regime"]["at_exit_decision"]["hmm_risk_on_probability"] == 0.0


def test_missing_decision_records_are_unavailable_not_inferred(world):
    t = _by_id(_collect(world, trade_id=5))[5]
    assert t["entry_decision"]["status"] == "unavailable"
    assert "entry_snapshot_id" in t["entry_decision"]["reason"]
    assert t["exit_decision"]["status"] == "unavailable"
    assert t["regime"]["at_entry_decision"]["status"] == "unavailable"


def test_snapshot_regime_never_uses_a_later_snapshot(world):
    t = _by_id(_collect(world, trade_id=10))[10]
    snap = t["regime"]["at_entry_snapshot"]
    assert snap["status"] == "ok"
    assert snap["hmm_regime_state"] == "bull"  # 14:00Z, not the 16:00Z "bear" one
    assert snap["source"].endswith("20261009T140000Z.json")
    assert snap["symbol_signal"]["action"] == "STRONG BUY"
    assert t["regime"]["at_exit_snapshot"]["hmm_regime_state"] == "sideways"


def test_snapshot_too_old_is_unavailable(world):
    # AGNC entered 2026-09-30: the oldest snapshot is 2026-10-09 (after) -> nothing prior.
    t = _by_id(_collect(world, trade_id=5))[5]
    assert t["regime"]["at_entry_snapshot"]["status"] == "unavailable"


def test_mfe_join_match_dedup_and_ambiguity(world):
    ids = _by_id(_collect(world))
    cg = ids[19]["excursion"]
    assert cg["status"] == "ok" and cg["mfe_pct"] == 0.086 and cg["mae_pct"] == 0.02
    assert cg["n_log_records"] == 2  # the XYZ record with the same price/dates is not counted
    assert "bridged" in cg["source"] and "symbol" in cg["source"]
    assert cg["logged_values_varied"] is False
    # Two genuinely different AMAT payloads: the newest is reported, and the
    # variation is disclosed with its range (never a silent pick).
    amat = ids[11]["excursion"]
    assert amat["status"] == "ok" and amat["mfe_pct"] == 0.05 and amat["mae_pct"] == 0.10
    assert amat["logged_values_varied"] is True
    assert amat["mfe_range_pct"] == [0.01, 0.05] and amat["mae_range_pct"] == [0.10, 0.17]
    assert "varied" in amat["source"] and "newest" in amat["source"]


def test_mfe_join_rejects_a_different_symbol_with_equal_price_and_dates(world):
    # MFIN has CGBD's entry price and UTC dates; only CGBD- and XYZ-labelled
    # records exist for that key, so MFIN gets nothing.
    mfin = _by_id(_collect(world, trade_id=20))[20]["excursion"]
    assert mfin["status"] == "unavailable"
    assert "symbol-labelled" in mfin["reason"]


def test_mfe_join_never_matches_a_record_without_symbol(world):
    lite = _by_id(_collect(world, trade_id=10))[10]["excursion"]
    assert lite["status"] == "unavailable"
    assert "1 older record(s)" in lite["reason"] and "no symbol" in lite["reason"]


def test_mfe_requires_a_bridged_trade(world):
    agnc = _by_id(_collect(world, trade_id=5))[5]["excursion"]
    assert agnc["status"] == "unavailable" and "not bridged" in agnc["reason"]


def test_ledger_date_convention_is_utc_calendar_date():
    # 2026-11-02 23:30 in New York is 2026-11-03 04:30 UTC: the log's naive-UTC date.
    assert tp._ledger_date("2026-11-02T23:30:00-05:00") == "2026-11-03"
    assert tp._ledger_date("2026-11-03T04:30:00") == "2026-11-03"  # naive = UTC
    assert tp._ledger_date(None) is None


def test_open_row_failure_is_surfaced_in_notes(world, monkeypatch):
    import scripts.feature_freeze_status as ffs

    def _boom(store):
        raise RuntimeError("positions table locked")
    monkeypatch.setattr(ffs, "_read_open_pipeline_rows", _boom)
    r = _collect(world)
    assert "positions table locked" in r["notes"]["open_rows_unavailable"]


def test_entry_snapshot_failure_is_surfaced_not_reported_as_missing(world, monkeypatch):
    from data.paper_account_store import PaperAccountStore

    def _boom(self, sid):
        raise RuntimeError("snapshot table corrupt")
    monkeypatch.setattr(PaperAccountStore, "get_entry_snapshot", _boom)
    r = _collect(world)
    t = _by_id(r)[10]
    assert t["entry_decision"]["status"] == "unavailable"
    assert "read failed" in t["entry_decision"]["reason"]
    assert "10" in r["notes"]["entry_snapshots_unavailable"]["trade_ids"]


def test_notes_empty_when_everything_read(world):
    assert _collect(world)["notes"] == {}


def test_entry_day_clump_counts_pipeline_entries_in_et(world):
    ids = _by_id(_collect(world))
    assert ids[10]["entry_day_et"] == "2026-10-09"
    assert ids[10]["entries_same_day"] == 2  # LITE + AMAT (excluded and manual rows don't count)
    agg = _collect(world)["aggregate"]
    assert agg["by_entry_day_et"]["2026-10-09"]["n"] == 2
    assert agg["by_entry_day_et"]["2026-10-09"]["win_rate"] == 0.0


def test_regime_aggregates_have_unavailable_bucket(world):
    agg = _collect(world)["aggregate"]
    assert agg["by_regime_at_entry_decision_macro_status"]["RISK ON"]["n"] == 3
    assert agg["by_regime_at_entry_decision_macro_status"]["unavailable"]["n"] == 2  # AGNC, MFIN
    assert agg["by_regime_at_entry_decision_hmm_risk_on"]["risk_on>=0.5"]["n"] == 3
    assert agg["by_regime_at_entry_snapshot_hmm_state"]["unavailable"]["n"] == 1


def test_selection_last_and_symbol(world):
    r = _collect(world, last=2)
    assert r["detailed"] is True
    assert [t["trade_id"] for t in r["trades"]] == [20, 19]  # newest exit first
    assert [t["trade_id"] for t in _collect(world, symbol="lite")["trades"]] == [10]
    assert _collect(world, trade_id=999)["trades"] == []


def test_missing_history_and_log_are_unavailable(world, tmp_path):
    r = tp.collect(db_url=world["url"], output_dir=tmp_path / "nope", log_dir=tmp_path / "nolog")
    t = _by_id(r)[19]
    assert t["regime"]["at_entry_snapshot"]["status"] == "unavailable"
    assert t["excursion"]["status"] == "unavailable"
    assert "not found" in t["excursion"]["reason"]
    assert r["sources"]["log_files_read"] == []


def test_empty_ledger_reports_nulls_not_zeros(tmp_path):
    url = _make_db(tmp_path, [])
    r = tp.collect(db_url=url, output_dir=tmp_path / "o", log_dir=tmp_path / "l")
    assert r["trades"] == [] and r["n_closed_trades_in_scope"] == 0
    o = r["aggregate"]["overall"]
    assert o == {"n": 0, "n_with_pnl": 0, "total_pnl": None, "mean_pnl": None,
                 "win_rate": None, "n_with_pnl_pct": 0, "mean_pnl_pct_on_entry_notional": None,
                 "mean_stored_realized_pnl_pct": None}


def test_ledger_db_without_tables_is_an_empty_report(tmp_path):
    db = tmp_path / "empty.db"
    import sqlite3
    sqlite3.connect(db).close()
    r = tp.collect(db_url=f"sqlite:///{db}", output_dir=tmp_path, log_dir=tmp_path)
    assert r["trades"] == []


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def _patch_collect(monkeypatch, world):
    real = tp.collect
    monkeypatch.setattr(tp, "collect", lambda **kw: real(
        db_url=world["url"], output_dir=world["out"], log_dir=world["logs"], **kw))


def test_cli_json_aggregate_only(world, monkeypatch, capsys):
    _patch_collect(monkeypatch, world)
    assert tp.main(["--aggregate", "--json"]) == 0
    out = json.loads(capsys.readouterr().out)
    assert "trades" not in out and out["aggregate"]["overall"]["n"] == 5


def test_cli_text_detail(world, monkeypatch, capsys):
    _patch_collect(monkeypatch, world)
    assert tp.main(["--trade-id", "2"]) == 0
    text = capsys.readouterr().out
    assert "EXCLUDED" in text and "Excluded from the freeze count" in text
    assert "Entry decision: unavailable" in text
    assert "MFE/MAE: unavailable" in text


def test_cli_failure_is_reported_not_fabricated(monkeypatch, capsys):
    def _boom(**kw):
        raise RuntimeError("db gone")
    monkeypatch.setattr(tp, "collect", _boom)
    assert tp.main(["--json"]) == 1
    assert json.loads(capsys.readouterr().out)["status"] == "unavailable"


# ---------------------------------------------------------------------------
# Pure helpers
# ---------------------------------------------------------------------------

def test_parse_post_trade_evaluations_skips_garbage():
    lines = [_ptev(1.0, "2026-01-01", "2026-01-02", 0.1, 0.2), "no json here\n",
             'x — {"metric": "post_trade_evaluation", bad\n',
             'x — {"metric": "other", "mfe": 1}\n']
    out = tp.parse_post_trade_evaluations(lines)
    assert len(out) == 1 and out[0]["mfe"] == 0.1


def test_null_mfe_and_mae_is_unavailable():
    trade = {"entry_ts": "2026-01-01T15:00:00+00:00", "exit_ts": "2026-01-02T15:00:00+00:00",
             "entry_price": 1.0, "symbol": "ABC", "side": "BUY", "bridge_status": "bridged"}
    p = [{"symbol": "ABC", "trade_entry_price": 1.0, "entry_date": "2026-01-01",
          "exit_date": "2026-01-02", "mfe": None, "mae": None}]
    out = tp.match_excursion(trade, p, ["investyo.log"])
    assert out["status"] == "unavailable" and "null MFE and MAE" in out["reason"]


def test_unrecognized_trade_side_is_unavailable():
    trade = {"entry_ts": "2026-01-01T15:00:00+00:00", "exit_ts": "2026-01-02T15:00:00+00:00",
             "entry_price": 1.0, "symbol": "ABC", "side": "?", "bridge_status": "bridged"}
    p = [{"symbol": "ABC", "trade_entry_price": 1.0, "entry_date": "2026-01-01",
          "exit_date": "2026-01-02", "mfe": 0.1, "mae": 0.1}]
    out = tp.match_excursion(trade, p, ["investyo.log"])
    assert out["status"] == "unavailable" and "side" in out["reason"]


def test_group_stats_ignores_unmeasured_pnl():
    g = tp._group_stats([{"realized_pnl": None, "realized_pnl_pct": None},
                         {"realized_pnl": 5.0, "realized_pnl_pct": 0.1}])
    assert g["n"] == 2 and g["n_with_pnl"] == 1 and g["win_rate"] == 1.0


# ---------------------------------------------------------------------------
# Entry-day clump counts every entry, the trade itself included
# ---------------------------------------------------------------------------

def test_excluded_trade_clump_counts_itself(world):
    ids = _by_id(_collect(world))
    # SPY (excluded) and AGNC both entered 2026-09-30 ET: the excluded trade's
    # clump must count itself (it used to report 1, i.e. only AGNC).
    assert ids[2]["excluded"] is True
    assert ids[2]["entry_day_et"] == ids[5]["entry_day_et"] == "2026-09-30"
    assert ids[2]["entries_same_day"] == 2
    assert ids[5]["entries_same_day"] == 2  # same day, same count for every trade on it


def test_entry_day_counts_includes_every_row_passed():
    rows = [{"entry_ts": "2026-10-09T15:01:09+00:00"}, {"entry_ts": "2026-10-09T15:01:08+00:00"}]
    assert tp.entry_day_counts(rows, [{"entry_ts": "2026-10-09T18:00:00+00:00"}]) == {
        "2026-10-09": 3}


# ---------------------------------------------------------------------------
# P&L basis: dollar P&L, win rate and mean % share one basis
# ---------------------------------------------------------------------------

def test_pnl_pct_uses_the_same_basis_as_dollar_pnl():
    # Long 10 @ 100 -> 100.10: price return +0.10%, but the stored P&L is net of a
    # $1.30 exit commission (old-basis example): 1.00 - 1.30 = -0.30 -> -0.03% of the $1,000 notional.
    t = {"realized_pnl": -0.30, "realized_pnl_pct": 0.001, "entry_price": 100.0, "qty": 10.0}
    assert tp.pnl_pct_on_entry_notional(t) == pytest.approx(-0.0003)
    g = tp._group_stats([{"realized_pnl": -0.30, "pnl_pct_on_entry_notional": -0.0003,
                          "stored_realized_pnl_pct": 0.001}])
    # Win rate and mean % net agree in sign (both say "loss"); the price return is separate.
    assert g["win_rate"] == 0.0
    assert g["mean_pnl_pct_on_entry_notional"] == pytest.approx(-0.0003)
    assert g["mean_stored_realized_pnl_pct"] == pytest.approx(0.001)


def test_pnl_pct_unmeasurable_is_none_not_zero():
    assert tp.pnl_pct_on_entry_notional({"realized_pnl": 5.0, "entry_price": 10.0, "qty": None}) is None
    assert tp.pnl_pct_on_entry_notional({"realized_pnl": 5.0, "entry_price": 0.0, "qty": 3.0}) is None
    assert tp.pnl_pct_on_entry_notional({"realized_pnl": None, "entry_price": 10.0, "qty": 3.0}) is None


def test_built_trade_carries_both_labelled_pcts(world):
    t = _by_id(_collect(world, trade_id=10))[10]
    # LITE: P&L -291.78 on 10 x 1103.0 notional; stored price return -0.256.
    assert t["pnl_pct_on_entry_notional"] == pytest.approx(-291.78 / 11030.0)
    assert t["stored_realized_pnl_pct"] == pytest.approx(-0.256)
    assert "realized_pnl_pct" not in t  # renamed: it was the price-only return


def test_trade_line_labels_the_pnl_basis(world):
    line = tp.format_trade_line(_by_id(_collect(world, trade_id=10))[10])
    assert "of entry notional" in line and "stored pct" in line
    assert "basis" in line or "net of entry+exit" in line


# ---------------------------------------------------------------------------
# MFE/MAE: side and window
# ---------------------------------------------------------------------------

_SHORT_TRADE = {"symbol": "XYZ", "side": "SELL", "bridge_status": "bridged",
                "entry_ts": "2026-11-02T15:00:00+00:00", "exit_ts": "2026-11-04T15:00:00+00:00",
                "entry_price": 50.0}


def _rec(**kw):
    base = {"metric": "post_trade_evaluation", "symbol": "XYZ", "trade_entry_price": 50.0,
            "entry_date": "2026-11-02", "exit_date": "2026-11-04", "mfe": 0.04, "mae": 0.02}
    base.update(kw)
    return base


def test_short_trade_rejects_long_only_record():
    out = tp.match_excursion(_SHORT_TRADE, [_rec()], ["investyo.log"])  # no side -> long-only
    assert out["status"] == "unavailable" and "long excursion" in out["reason"]


def test_short_trade_uses_short_record():
    out = tp.match_excursion(_SHORT_TRADE, [_rec(), _rec(side="short", bars="daily", mfe=0.02,
                                                          mae=0.04)], ["investyo.log"])
    assert out["status"] == "ok" and out["side"] == "short"
    assert out["mfe_pct"] == 0.02 and out["mae_pct"] == 0.04
    assert "short excursion" in out["source"] and "entry day to the exit day" in out["source"]


def test_long_trade_rejects_short_record():
    long_trade = dict(_SHORT_TRADE, side="BUY")
    out = tp.match_excursion(long_trade, [_rec(side="short")], ["investyo.log"])
    assert out["status"] == "unavailable"


def test_calendar_day_window_record_supersedes_legacy():
    long_trade = dict(_SHORT_TRADE, side="BUY")
    out = tp.match_excursion(long_trade, [_rec(mfe=0.01, mae=0.01),  # legacy window
                                          _rec(side="long", bars="daily")], ["investyo.log"])
    assert out["status"] == "ok" and out["window"] == "daily" and out["mfe_pct"] == 0.04
    assert "can fall before the entry fill or after the exit fill" in out["source"]


def test_legacy_only_record_is_labelled():
    long_trade = dict(_SHORT_TRADE, side="BUY")
    out = tp.match_excursion(long_trade, [_rec()], ["investyo.log"])
    assert out["status"] == "ok" and out["window"] == "legacy"
    assert "entry-day bar was left out" in out["source"]


# ---------------------------------------------------------------------------
# MFE/MAE: re-logged records -- float tolerance, newest wins, variation disclosed
# ---------------------------------------------------------------------------

_LONG_TRADE = dict(_SHORT_TRADE, side="BUY")


def test_float_noise_between_relogs_is_one_measurement():
    recs = [_rec(side="long", bars="daily", mfe=0.04, mae=0.02),
            _rec(side="long", bars="daily", mfe=0.04 + 3e-7, mae=0.02 * (1 + 5e-5))]
    out = tp.match_excursion(_LONG_TRADE, recs, ["investyo.log"])
    assert out["status"] == "ok" and out["logged_values_varied"] is False
    assert out["n_log_records"] == 2 and "varied" not in out["source"]
    assert "mfe_range_pct" not in out


def test_real_drift_reports_newest_with_range():
    recs = [_rec(side="long", bars="daily", mfe=0.040, mae=0.020),
            _rec(side="long", bars="daily", mfe=0.041, mae=0.020)]  # exit-day bar grew
    out = tp.match_excursion(_LONG_TRADE, recs, ["investyo.log"])
    assert out["status"] == "ok" and out["mfe_pct"] == 0.041 and out["mae_pct"] == 0.020
    assert out["logged_values_varied"] is True
    assert out["mfe_range_pct"] == [0.040, 0.041] and out["mae_range_pct"] == [0.020, 0.020]
    assert "2 measured records" in out["source"] and "newest" in out["source"]


def test_newer_window_wins_even_when_legacy_records_differ():
    recs = [_rec(mfe=0.01, mae=0.01), _rec(mfe=0.02, mae=0.03),  # legacy, differing
            _rec(side="long", bars="daily")]
    out = tp.match_excursion(_LONG_TRADE, recs, ["investyo.log"])
    assert out["status"] == "ok" and out["window"] == "daily"
    assert out["mfe_pct"] == 0.04 and out["logged_values_varied"] is False


def test_null_newest_record_falls_back_to_newest_measured():
    recs = [_rec(side="long", bars="daily", mfe=0.04, mae=0.02),
            _rec(side="long", bars="daily", mfe=None, mae=None)]  # a failed-fetch cycle
    out = tp.match_excursion(_LONG_TRADE, recs, ["investyo.log"])
    assert out["status"] == "ok" and out["mfe_pct"] == 0.04 and out["mae_pct"] == 0.02
    assert out["logged_values_varied"] is False


def test_rotations_are_read_oldest_first_so_the_live_log_is_newest(tmp_path):
    def line(mfe):
        payload = {"metric": "post_trade_evaluation", "symbol": "XYZ", "trade_entry_price": 50.0,
                   "entry_date": "2026-11-02", "exit_date": "2026-11-04", "mfe": mfe,
                   "mae": 0.02, "side": "long", "bars": "daily"}
        return "2026-11-16 12:33:57  INFO      QuantTelemetry — " + json.dumps(payload) + "\n"
    (tmp_path / "investyo.log.2").write_text(line(0.030))  # oldest
    (tmp_path / "investyo.log.1").write_text(line(0.035))
    (tmp_path / "investyo.log").write_text(line(0.040))    # newest
    payloads, read = tp.read_post_trade_evaluations(tmp_path)
    assert [p["mfe"] for p in payloads] == [0.030, 0.035, 0.040]
    assert read == ["investyo.log", "investyo.log.1", "investyo.log.2"]
    out = tp.match_excursion(_LONG_TRADE, payloads, read)
    assert out["mfe_pct"] == 0.040 and out["mfe_range_pct"] == [0.030, 0.040]


def test_varied_excursion_text_line_names_the_range(world):
    line = "\n".join(tp.format_trade(_by_id(_collect(world, trade_id=11))[11]))
    assert "varied" in line and "1.0000% to 5.0000%" in line


def test_sell_short_trade_matches_short_record():
    # Review finding: EvaluationEngine maps sell_short -> short, so its excursion is
    # logged with side "short"; the postmortem must accept the same vocabulary.
    trade = dict(_SHORT_TRADE, side="sell_short")
    out = tp.match_excursion(trade, [_rec(side="short", bars="daily", mfe=0.02, mae=0.04)],
                             ["investyo.log"])
    assert out["status"] == "ok" and out["side"] == "short"
    assert out["mfe_pct"] == 0.02 and out["mae_pct"] == 0.04


def test_sell_short_trade_rejects_long_only_record():
    trade = dict(_SHORT_TRADE, side=" SELL_SHORT ")
    out = tp.match_excursion(trade, [_rec()], ["investyo.log"])  # no side -> long-only
    assert out["status"] == "unavailable" and "long excursion" in out["reason"]


def test_missing_trade_side_is_unavailable_not_assumed_long():
    trade = dict(_SHORT_TRADE, side=None)
    out = tp.match_excursion(trade, [_rec(side="long", bars="daily")], ["investyo.log"])
    assert out["status"] == "unavailable" and "side" in out["reason"]


def test_trade_side_wrapper_uses_shared_vocabulary():
    assert tp._trade_side("sell_short") == "short"
    assert tp._trade_side("BUY") == "long"
    assert tp._trade_side(None) is None
    assert tp._trade_side("") is None
    assert tp._trade_side("?") is None


def test_entry_and_exit_records_surface_macro_inputs():
    macro = {"vix": 16.5, "kill_switch": False, "macro_inputs_status": "ok"}
    entry = tp.entry_record({"key_indicators_json": json.dumps({"score": 70, "macro_inputs": macro})}, "snap-1")
    assert entry["macro_inputs"] == macro
    exit_ = tp.exit_record({"exit_context_json": json.dumps({"exit_signal": "SELL", "macro_inputs": macro}),
                            "exit_price": 10.0})
    assert exit_["macro_inputs"] == macro
    # Rows from before context schema v2 have no macro_inputs: None, not invented.
    old = tp.exit_record({"exit_context_json": json.dumps({"exit_signal": "SELL"}), "exit_price": 10.0})
    assert old["macro_inputs"] is None


# ---------------------------------------------------------------------------
# #1194 (2026-11-18): realized_pnl is net of entry AND exit costs
# ---------------------------------------------------------------------------

def test_cost_basis_is_marked_by_exit_time():
    assert tp.cost_basis({"exit_ts": "2026-11-17T20:59:59+00:00"}) == "pre_2026_11_18_basis"
    assert tp.cost_basis({"exit_ts": "2026-11-18T00:00:00+00:00"}) == "net_entry_and_exit"
    assert tp.cost_basis({"exit_ts": "2026-12-01T15:00:00"}) == "net_entry_and_exit"  # naive = UTC
    assert tp.cost_basis({"exit_ts": None}) == "unavailable"
    assert tp.cost_basis({}) == "unavailable"


def test_group_by_cost_basis_keeps_bases_apart_and_labels_are_corrected():
    rows = [
        {"realized_pnl": 5.0, "pnl_pct_on_entry_notional": 0.01, "stored_realized_pnl_pct": 0.02,
         "cost_basis": "pre_2026_11_18_basis"},
        {"realized_pnl": -1.0, "pnl_pct_on_entry_notional": -0.002, "stored_realized_pnl_pct": -0.002,
         "cost_basis": "net_entry_and_exit"},
    ]
    by = tp._by(rows, lambda t: t["cost_basis"])
    assert set(by) == {"net_entry_and_exit", "pre_2026_11_18_basis"}
    assert by["net_entry_and_exit"]["win_rate"] == 0.0
    assert by["pre_2026_11_18_basis"]["win_rate"] == 1.0
    text = " ".join(tp.aggregate([{**r, "excluded": False, "close_reason": "x", "entry_day_et": "d",
                                   "entry_decision": {}, "regime": {"at_entry_snapshot": {}}}
                                  for r in rows])["notes"])
    assert "net of entry AND exit costs" in text and "exit commission only before" in text
    assert "price move only" not in text and "before any cost" not in text


def test_built_trade_has_cost_basis_and_line_names_it(world):
    t = _by_id(_collect(world, trade_id=10))[10]
    assert t["cost_basis"] in {"net_entry_and_exit", "pre_2026_11_18_basis", "unavailable"}
    assert tp.cost_basis({"exit_ts": t["exit_ts"]}) == t["cost_basis"]
    line = tp.format_trade_line(t)
    assert ("net of entry+exit costs" in line) or ("OLD basis" in line) or ("unavailable" in line)
    assert "before any cost" not in line and "net of exit cost" not in line
