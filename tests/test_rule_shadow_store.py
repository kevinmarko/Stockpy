"""Tests for data/rule_shadow_store.py (rule-study shadow ledger)."""
from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pandas as pd
import pytest

from data import rule_shadow_store as rss
from data.rule_shadow_store import FRAME_COLUMNS, RuleShadowStore

T0 = datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc)


def _store(tmp_path, name="rs.db", **kw):
    return RuleShadowStore(f"sqlite:///{tmp_path / name}", **kw)


def _leg(arm="A", sym="AAPL", ts=T0, mult=2.5, **kw):
    d = {"study_id": "s2_atr_stop", "arm": arm, "symbol": sym, "source_entry_ts": ts,
         "source_entry_price": 100.0, "qty": 3.0, "atr_multiple": mult,
         "entry_atr": 2.0, "atr_source": "entry_snapshot"}
    d.update(kw)
    return d


def test_open_is_insert_or_ignore(tmp_path):
    st = _store(tmp_path)
    legs = [_leg("A"), _leg("B", mult=2.0), _leg("C", mult=3.5)]
    assert st.open_legs(legs, opened_at=T0, opened_cycle_id="c1") == 3
    assert st.open_legs(legs, opened_at=T0 + timedelta(minutes=5), opened_cycle_id="c2") == 0
    # Same key given as naive UTC is the same leg.
    assert st.open_legs([_leg("A", ts=T0.replace(tzinfo=None))], opened_at=T0) == 0
    df = st.read_frame()
    assert len(df) == 3
    assert list(df.columns) == FRAME_COLUMNS
    assert set(df["status"]) == {"open"}
    assert df["opened_cycle_id"].tolist() == ["c1"] * 3


def test_timestamps_read_back_utc_aware(tmp_path):
    st = _store(tmp_path)
    eastern = T0.astimezone(timezone(timedelta(hours=-5)))
    st.open_legs([_leg(ts=eastern)], opened_at=T0)
    ts = st.read_frame()["source_entry_ts"].iloc[0]
    assert ts.tzinfo is not None and ts == pd.Timestamp(T0)


def test_missing_values_stay_null_not_zero(tmp_path):
    st = _store(tmp_path)
    st.open_legs([_leg(entry_atr=None, qty=float("nan"), atr_source="unavailable")], opened_at=T0)
    row = st.read_frame().iloc[0]
    assert pd.isna(row["entry_atr"]) and pd.isna(row["qty"]) and pd.isna(row["market_cap"])
    assert row["atr_source"] == "unavailable"


def test_leg_without_a_usable_anchor_is_not_stored(tmp_path):
    st = _store(tmp_path)
    assert st.open_legs([_leg(source_entry_price=0.0), _leg(source_entry_ts=None),
                         _leg(source_entry_price=float("nan"))], opened_at=T0) == 0


def test_close_is_idempotent_and_only_from_open(tmp_path):
    st = _store(tmp_path)
    st.open_legs([_leg()], opened_at=T0)
    leg_id = int(st.read_frame()["id"].iloc[0])
    kw = dict(exit_ts=T0 + timedelta(days=2), exit_price=95.0, close_reason="stop_atr",
              exit_cycle_id="c9", gross_ret=-0.05, net_ret=-0.0512, holding_days=2.0)
    assert st.close_leg(leg_id, **kw) is True
    assert st.close_leg(leg_id, **{**kw, "exit_price": 1.0}) is False
    row = st.read_frame().iloc[0]
    assert row["status"] == "closed" and row["exit_price"] == 95.0 and row["close_reason"] == "stop_atr"
    assert st.open_legs_frame().empty


def test_mark_seen_and_bump_missing_once_per_session(tmp_path):
    st = _store(tmp_path)
    st.open_legs([_leg()], opened_at=T0)
    leg_id = int(st.read_frame()["id"].iloc[0])
    assert st.mark_seen([leg_id], price=101.5, seen_at=T0) == 1
    assert st.mark_seen([leg_id], price=float("nan"), seen_at=T0) == 1  # NaN never overwrites
    assert st.read_frame()["last_price"].iloc[0] == 101.5
    r1 = st.bump_missing([leg_id], session_date="2026-11-24", now=T0)
    r2 = st.bump_missing([leg_id], session_date="2026-11-24", now=T0)
    assert r1 == {"bumped": 1, "row_lost": 0} and r2 == {"bumped": 0, "row_lost": 0}
    st.bump_missing([leg_id], session_date="2026-11-25", now=T0)
    r3 = st.bump_missing([leg_id], session_date="2026-11-26", now=T0)
    assert r3 == {"bumped": 1, "row_lost": 1}
    row = st.read_frame().iloc[0]
    assert row["status"] == "row_lost" and row["rows_missing_sessions"] == 3
    # A lost leg is no longer open and can't be closed.
    assert st.close_leg(leg_id, exit_ts=T0, exit_price=1.0, close_reason="x", exit_cycle_id=None,
                        gross_ret=None, net_ret=None, holding_days=None) is False


def test_seen_resets_the_missing_counter(tmp_path):
    st = _store(tmp_path)
    st.open_legs([_leg()], opened_at=T0)
    leg_id = int(st.read_frame()["id"].iloc[0])
    st.bump_missing([leg_id], session_date="2026-11-24", now=T0)
    st.bump_missing([leg_id], session_date="2026-11-25", now=T0)
    st.mark_seen([leg_id], price=100.0, seen_at=T0)
    st.bump_missing([leg_id], session_date="2026-11-26", now=T0)
    row = st.read_frame().iloc[0]
    assert row["status"] == "open" and row["rows_missing_sessions"] == 1


def test_mark_row_lost(tmp_path):
    st = _store(tmp_path)
    st.open_legs([_leg()], opened_at=T0)
    leg_id = int(st.read_frame()["id"].iloc[0])
    assert st.mark_row_lost(leg_id, now=T0) is True
    assert st.mark_row_lost(leg_id, now=T0) is False


def test_open_leg_symbols_newest_first_and_capped(tmp_path):
    st = _store(tmp_path)
    st.open_legs([_leg(sym="OLD", ts=T0), _leg(sym="MID", ts=T0 + timedelta(days=1)),
                  _leg(sym="NEW", ts=T0 + timedelta(days=2)), _leg("B", sym="NEW", ts=T0 + timedelta(days=2))],
                 opened_at=T0)
    assert st.open_leg_symbols() == ["NEW", "MID", "OLD"]
    assert st.open_leg_symbols(limit=2) == ["NEW", "MID"]
    assert st.open_leg_symbols(limit=0) == []
    old_id = int(st.read_frame().query("symbol == 'OLD'")["id"].iloc[0])
    st.mark_row_lost(old_id, now=T0)
    assert st.open_leg_symbols() == ["NEW", "MID"]


def test_readonly_store_never_writes_and_reads_empty_when_absent(tmp_path):
    path = tmp_path / "absent.db"
    ro = RuleShadowStore(f"sqlite:///{path}", readonly=True)
    assert ro.read_frame().empty
    assert ro.open_leg_symbols(limit=5) == []
    with pytest.raises(RuntimeError):
        ro.open_legs([_leg()], opened_at=T0)
    assert not path.exists()


def test_readonly_reads_what_a_writer_wrote(tmp_path):
    _store(tmp_path, "shared.db").open_legs([_leg()], opened_at=T0)
    ro = _store(tmp_path, "shared.db", readonly=True)
    assert len(ro.read_frame()) == 1


def test_strict_read_raises_on_db_error(tmp_path):
    st = _store(tmp_path)
    st.open_legs([_leg()], opened_at=T0)

    class Boom:
        def __call__(self):
            raise RuntimeError("db down")

    st.Session = Boom()
    assert st.read_frame().empty
    with pytest.raises(RuntimeError):
        st.read_frame(strict=True)


def test_default_store_is_isolated_by_conftest(tmp_path):
    # conftest's _isolate_rule_shadow_db_in_tests redirects a bare store.
    url = rss.resolve_database_url()
    assert "isolated_rule_shadow" in url or "session_rule_shadow" in url
