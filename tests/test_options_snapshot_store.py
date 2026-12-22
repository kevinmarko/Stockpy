"""Store of the options recorder and shadow book (data/options_snapshot_store.py)."""
from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

import data.options_snapshot_store as oss
import db_config

NOW = datetime(2027, 1, 4, 15, 30, tzinfo=timezone.utc)
DAY = date(2027, 1, 4)


def _meta(**over):
    return {"underlying": "SPY", "session_date": DAY, "fetched_at": NOW, "underlying_price": 700.0,
            "underlying_bid": 699.9, "underlying_ask": 700.1, "underlying_quote_at": NOW,
            "source": "yfinance", "status": "ok", "missing_expiries": "[]", **over}


def _quote(**over):
    return {"expiry": date(2027, 2, 19), "strike": 700.0, "right": "P", "bid": 5.0, "ask": 5.1, **over}


def test_second_write_for_a_session_is_refused_and_first_is_unchanged():
    store = oss.OptionsSnapshotStore()
    assert store.write_snapshot(_meta(), [_quote()]) is not None
    assert store.write_snapshot(_meta(underlying_price=1.0), [_quote(bid=9.0), _quote()]) is None
    snap = store.get_snapshot("SPY", DAY)
    assert snap["underlying_price"] == 700.0 and [q["bid"] for q in snap["quotes"]] == [5.0]
    assert snap["fetched_at"] == NOW


def test_nan_and_missing_numbers_are_null():
    store = oss.OptionsSnapshotStore()
    store.write_snapshot(_meta(underlying_bid=float("nan")), [_quote(bid=float("nan"), iv=float("inf"))])
    snap = store.get_snapshot("SPY", DAY)
    assert snap["underlying_bid"] is None
    assert snap["quotes"][0]["bid"] is None and snap["quotes"][0]["iv"] is None
    assert snap["quotes"][0]["volume"] is None


def test_snapshot_and_quotes_are_one_transaction():
    store = oss.OptionsSnapshotStore()
    with pytest.raises(Exception):
        store.write_snapshot(_meta(), [_quote(), _quote(expiry=None)])  # NOT NULL fails mid-write
    assert store.get_snapshot("SPY", DAY) is None
    with store.engine.connect() as conn:
        assert conn.exec_driver_sql("select count(*) from option_quotes").scalar() == 0


def test_close_first_write_wins_and_unusable_close_is_not_stored():
    store = oss.OptionsSnapshotStore()
    assert store.write_close("SPY", DAY, float("nan"), NOW, "x") is False
    assert store.get_close("SPY", DAY) is None
    assert store.write_close("SPY", DAY, 700.0, NOW, "x") is True
    assert store.write_close("SPY", DAY, 1.0, NOW, "x") is False
    assert store.get_close("SPY", DAY) == 700.0


def _trade(**over):
    return {"arm": "put", "underlying": "SPY", "entry_session": DAY, "entry_snapshot_id": 1,
            "expiry": date(2027, 2, 19), "short_strike": 700.0, "entry_short_bid": 5.0,
            "entry_credit": 5.0, "entry_fees": 0.65, "short_delta": -0.5, "net_delta": 0.5,
            "control_shares": 50.0, "control_entry_price": 700.1,
            "short_rate": 0.04, "short_rate_date": date(2026, 12, 31), **over}


def test_one_open_trade_per_arm_and_one_decision_per_session():
    store = oss.OptionsSnapshotStore()
    assert store.record_decision(DAY, "put", "entry", "opened", trade=_trade()) is True
    assert store.record_decision(DAY, "put", "entry", "opened", trade=_trade()) is False
    assert store.record_decision(date(2027, 1, 5), "put", "entry", "opened",
                                 trade=_trade(entry_session=date(2027, 1, 5))) is False
    assert len(store.trades()) == 1 and len(store.runs()) == 1


FINAL = dict.fromkeys(oss.FINAL_COLUMNS, 1.0)


def test_an_exit_is_written_once_and_final_values_cannot_change_it():
    store = oss.OptionsSnapshotStore()
    store.record_decision(DAY, "put", "entry", "opened", trade=_trade())
    trade_id = store.trades()[0]["id"]
    assert store.finalize_trade(trade_id, FINAL) is False  # still open
    with pytest.raises(ValueError):
        store.record_exit(trade_id, {"exit_reason": "a", "option_pnl": 1.0})
    assert store.record_exit(trade_id, {"exit_reason": "a"}) is True
    assert store.record_exit(trade_id, {"exit_reason": "b"}) is False
    assert store.record_decision(DAY, "put", "exit", "exited", close_id=trade_id,
                                 fields={"exit_reason": "b"}) is False
    for bad in ({**FINAL, "exit_reason": "b"}, {"d_pct": 1.0}, {**FINAL, "d_pct": float("nan")}):
        with pytest.raises(ValueError):
            store.finalize_trade(trade_id, bad)
    assert store.finalize_trade(trade_id, FINAL) is True
    assert store.finalize_trade(trade_id, FINAL) is False
    trade = store.trades()[0]
    assert trade["exit_reason"] == "a" and trade["status"] == "closed" and len(store.runs()) == 1


def test_missed_never_replaces_a_decision_or_a_stored_snapshot():
    store = oss.OptionsSnapshotStore()
    store.note_rejected_snapshot(DAY, "x")
    store.note_rejected_snapshot(DAY, "y")
    assert store.runs()[0]["reason"] == "y"
    store.write_snapshot(_meta(), [_quote()])
    store.record_decision(DAY, "put", "entry", "no_trade", "z")
    assert store.record_missed(DAY, "recorder", "snapshot", "m") is False
    assert store.record_missed(DAY, "put", "entry", "m") is False
    assert [(r["outcome"], r["reason"]) for r in store.runs()] == [("stored", None), ("no_trade", "z")]


def test_rate_is_first_write_wins_bounded_by_age_and_never_same_day():
    store = oss.OptionsSnapshotStore()
    assert store.write_rate(DAY, DAY, 0.04, NOW, "x") is False
    assert store.write_rate(DAY, date(2026, 12, 31), float("nan"), NOW, "x") is False
    assert store.write_rate(DAY, date(2026, 12, 31), 0.04, NOW, "x") is True
    assert store.write_rate(DAY, date(2026, 12, 31), 0.05, NOW, "x") is False
    assert store.rate_for(date(2027, 1, 7), 7) == (date(2026, 12, 31), 0.04)
    assert store.rate_for(date(2027, 1, 8), 7) is None
    assert store.rate_for(date(2027, 1, 3), 7) is None  # a later session's rate is not used


def test_database_is_its_own_file_and_never_the_main_one(tmp_path, monkeypatch):
    from settings import settings
    monkeypatch.setattr(settings, "LOCAL_DATA_ROOT", tmp_path)
    main = f"sqlite:///{tmp_path / 'quant_platform.db'}"
    url, reason = db_config.resolve_options_snapshot_database_url(main)
    assert url == f"sqlite:///{tmp_path / 'options_snapshots.db'}" and reason is None
    url, reason = db_config.resolve_options_snapshot_database_url(
        f"sqlite:///{tmp_path / 'options_snapshots.db'}")
    assert url is None and "main database" in reason
