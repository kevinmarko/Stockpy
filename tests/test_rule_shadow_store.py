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


def test_weight_round_trips_and_exit_legs_leave_it_null(tmp_path):
    st = _store(tmp_path)
    st.open_legs([_leg("A", weight=0.025), _leg("B", mult=2.0), _leg("C", mult=3.5, weight=float("nan")),
                  _leg("D", weight=0.0), _leg("E", weight=-0.1)], opened_at=T0)
    w = st.read_frame().set_index("arm")["weight"]
    assert w["A"] == pytest.approx(0.025)
    assert w[["B", "C", "D", "E"]].isna().all()  # missing / non-finite / non-positive -> NULL, never 0


def _old_table_db(tmp_path):
    """A rule_shadow_legs table as it shipped before the weight column, with one leg."""
    from sqlalchemy import Column, MetaData, Table, create_engine

    path = tmp_path / "old.db"
    engine = create_engine(f"sqlite:///{path}")
    md = MetaData()
    cols = [Column(c.name, c.type, primary_key=c.primary_key, nullable=c.nullable)
            for c in rss.RuleShadowLeg.__table__.columns if c.name != "weight"]
    Table(rss.TABLE_NAME, md, *cols)
    md.create_all(engine)
    with engine.begin() as conn:
        conn.execute(md.tables[rss.TABLE_NAME].insert().values(
            study_id="s2_atr_stop", arm="A", symbol="OLD", source_entry_ts=T0.replace(tzinfo=None),
            source_entry_price=100.0, atr_multiple=2.5, opened_at=T0.replace(tzinfo=None),
            status="open", rows_missing_sessions=0,
        ))
    engine.dispose()
    return path


def test_migration_adds_weight_to_an_old_table_idempotently(tmp_path):
    from sqlalchemy import inspect as sa_inspect

    path = _old_table_db(tmp_path)
    # A read-only store on the old table never migrates and reads weight as None.
    ro = RuleShadowStore(f"sqlite:///{path}", readonly=True)
    df = ro.read_frame(strict=True)
    assert list(df.columns) == FRAME_COLUMNS and len(df) == 1 and pd.isna(df["weight"].iloc[0])
    assert "weight" not in {c["name"] for c in sa_inspect(ro.engine).get_columns(rss.TABLE_NAME)}
    # A writer adds the column on first write, keeps the old row, and stores the new weight.
    st = RuleShadowStore(f"sqlite:///{path}")
    assert st.open_legs([_leg("A", sym="NEW", weight=0.04)], opened_at=T0) == 1
    df = st.read_frame(strict=True).set_index("symbol")
    assert pd.isna(df.loc["OLD", "weight"]) and df.loc["NEW", "weight"] == pytest.approx(0.04)
    # Idempotent: a second writer on the migrated table changes nothing.
    st2 = RuleShadowStore(f"sqlite:///{path}")
    assert st2.open_legs([_leg("B", sym="NEW2", weight=0.01)], opened_at=T0) == 1
    names = [c["name"] for c in sa_inspect(st2.engine).get_columns(rss.TABLE_NAME)]
    assert names.count("weight") == 1
    assert len(RuleShadowStore(f"sqlite:///{path}", readonly=True).read_frame()) == 3


def test_default_store_is_isolated_by_conftest(tmp_path):
    # conftest's _isolate_rule_shadow_db_in_tests redirects a bare store.
    url = rss.resolve_database_url()
    assert "isolated_rule_shadow" in url or "session_rule_shadow" in url


# -- migration race (check-then-ALTER) -------------------------------------------

def test_migration_tolerates_a_concurrent_writer_adding_the_column(tmp_path, monkeypatch):
    path = _old_table_db(tmp_path)
    RuleShadowStore(f"sqlite:///{path}").open_legs([_leg("A", sym="X")], opened_at=T0)  # adds weight
    st = RuleShadowStore(f"sqlite:///{path}")
    real = st._table_columns
    calls = []

    def stale_then_real():
        calls.append(1)
        cols = real()
        return (cols - {"weight"}) if len(calls) == 1 else cols  # first inspect predates the ALTER

    monkeypatch.setattr(st, "_table_columns", stale_then_real)
    assert st.open_legs([_leg("B", sym="Y", weight=0.02)], opened_at=T0) == 1
    assert len(calls) == 2  # re-inspected after the duplicate-column error


def test_migration_reraises_when_the_column_is_still_missing(tmp_path, monkeypatch):
    from sqlalchemy.exc import OperationalError

    path = _old_table_db(tmp_path)
    RuleShadowStore(f"sqlite:///{path}").open_legs([_leg("A", sym="X")], opened_at=T0)
    st = RuleShadowStore(f"sqlite:///{path}")
    real = st._table_columns
    monkeypatch.setattr(st, "_table_columns", lambda: real() - {"weight"})  # never sees it
    with pytest.raises(OperationalError):
        st.open_legs([_leg("B", sym="Y")], opened_at=T0)


# -- rule_study_runs ------------------------------------------------------------

def test_record_study_run_is_insert_or_ignore(tmp_path):
    st = _store(tmp_path)
    kw = dict(session_date="2026-11-25", cycle_id="c1", ran_at=T0)
    assert st.record_study_run("s3_entry_rules", **kw) is True
    assert st.record_study_run("s3_entry_rules", **kw) is False
    assert st.record_study_run("s3_entry_rules", session_date="2026-11-25", cycle_id="c2", ran_at=T0) is True
    assert st.record_study_run("s3_entry_rules", session_date="2026-11-26", cycle_id="c3", ran_at=T0) is True
    assert st.observed_sessions("s3_entry_rules") == {"2026-11-25", "2026-11-26"}
    assert st.observed_sessions("s2_atr_stop") == set()


def test_observed_sessions_counts_only_ok_rows(tmp_path):
    st = _store(tmp_path)
    st.record_study_run("s3_entry_rules", session_date="2026-11-25", cycle_id="c1", ran_at=T0)
    st.record_study_run("s3_entry_rules", session_date="2026-11-26", cycle_id="c2", ran_at=T0, status="other")
    assert st.observed_sessions("s3_entry_rules") == {"2026-11-25"}


@pytest.mark.parametrize("bad", [dict(session_date=None), dict(session_date="2026-11"),
                                 dict(cycle_id=""), dict(ran_at=None)])
def test_record_study_run_refuses_an_unusable_key(tmp_path, bad):
    st = _store(tmp_path)
    kw = {"session_date": "2026-11-25", "cycle_id": "c1", "ran_at": T0, **bad}
    with pytest.raises(ValueError):
        st.record_study_run("s3_entry_rules", **kw)
    assert st.observed_sessions("s3_entry_rules") == set()


def test_observed_sessions_without_the_table_is_empty_and_never_creates_it(tmp_path):
    from sqlalchemy import inspect as sa_inspect

    path = _old_table_db(tmp_path)  # a legs table only, as before rule_study_runs shipped
    ro = RuleShadowStore(f"sqlite:///{path}", readonly=True)
    assert ro.observed_sessions("s3_entry_rules", strict=True) == set()
    assert not sa_inspect(ro.engine).has_table(rss.RUNS_TABLE_NAME)
    # A writer creates it idempotently next to the existing legs table.
    RuleShadowStore(f"sqlite:///{path}").record_study_run(
        "s3_entry_rules", session_date="2026-11-25", cycle_id="c1", ran_at=T0)
    RuleShadowStore(f"sqlite:///{path}").record_study_run(
        "s3_entry_rules", session_date="2026-11-25", cycle_id="c2", ran_at=T0)
    assert ro.observed_sessions("s3_entry_rules") == {"2026-11-25"}
    assert len(RuleShadowStore(f"sqlite:///{path}", readonly=True).read_frame()) == 1


def test_observed_sessions_read_failure_is_empty_unless_strict(tmp_path, monkeypatch):
    st = _store(tmp_path)
    st.record_study_run("s3_entry_rules", session_date="2026-11-25", cycle_id="c1", ran_at=T0)

    def boom(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(st, "Session", boom)
    assert st.observed_sessions("s3_entry_rules") == set()
    with pytest.raises(RuntimeError):
        st.observed_sessions("s3_entry_rules", strict=True)


# -- open_leg_symbols_by_study ----------------------------------------------------

def test_open_leg_symbols_by_study_orders_each_study_newest_first(tmp_path):
    st = _store(tmp_path)
    st.open_legs([_leg("A", sym="OLD", ts=T0), _leg("A", sym="NEW", ts=T0 + timedelta(days=1)),
                  _leg("A", sym="S3X", ts=T0 + timedelta(days=2), study_id="s3_entry_rules")],
                 opened_at=T0)
    out = st.open_leg_symbols_by_study(["s2_atr_stop", "s3_entry_rules", "s9_none"])
    assert out == {"s2_atr_stop": ["NEW", "OLD"], "s3_entry_rules": ["S3X"], "s9_none": []}


# -- legs + marker in one transaction ----------------------------------------------

_RUN = dict(study_id="s3_entry_rules", session_date="2026-11-25", cycle_id="c1", ran_at=T0)


def _s3leg(arm="A", sym="AAA", **kw):
    return _leg(arm, sym=sym, study_id="s3_entry_rules", weight=0.02, **kw)


def test_open_legs_and_record_run_writes_both_and_is_idempotent(tmp_path):
    st = _store(tmp_path)
    legs = [_s3leg("A"), _s3leg("B")]
    assert st.open_legs_and_record_run(legs, opened_at=T0, opened_cycle_id="c1", **_RUN) == 2
    assert st.open_legs_and_record_run(legs, opened_at=T0, opened_cycle_id="c1", **_RUN) == 0
    assert len(st.read_frame()) == 2 and st.observed_sessions("s3_entry_rules") == {"2026-11-25"}
    # A marker alone (a session with no candidate).
    assert st.open_legs_and_record_run([], opened_at=T0, opened_cycle_id="c2",
                                       **{**_RUN, "cycle_id": "c2"}) == 0


def test_a_failing_marker_rolls_the_legs_back(tmp_path, monkeypatch):
    st = _store(tmp_path)

    def boom(conn, run):
        raise RuntimeError("runs table locked")

    monkeypatch.setattr(st, "_insert_run", boom)
    with pytest.raises(RuntimeError):
        st.open_legs_and_record_run([_s3leg("A"), _s3leg("B")], opened_at=T0, opened_cycle_id="c1", **_RUN)
    assert st.read_frame().empty


def test_an_unusable_marker_key_writes_nothing(tmp_path):
    st = _store(tmp_path)
    with pytest.raises(ValueError):
        st.open_legs_and_record_run([_s3leg("A")], opened_at=T0, opened_cycle_id="c1",
                                    **{**_RUN, "session_date": None})
    assert st.read_frame().empty


def test_an_unmeasured_status_is_stored_whole_and_not_observed(tmp_path):
    from sqlalchemy import text

    st = _store(tmp_path)
    status = rss.RUN_STATUS_UNMEASURED_PREFIX + "entry_count_unavailable"
    st.open_legs_and_record_run([], opened_at=T0, opened_cycle_id="c1", status=status, **_RUN)
    with st.engine.connect() as conn:
        assert conn.execute(text("SELECT status FROM rule_study_runs")).scalar() == status
    assert st.observed_sessions("s3_entry_rules") == set()


def test_insert_or_ignore_uses_the_unique_key_with_no_pre_read(tmp_path):
    st = _store(tmp_path)
    st.open_legs([_leg("A")], opened_at=T0)
    assert st._unique_key_enforced(rss.TABLE_NAME, rss._LEG_KEY) is True
    assert st._unique_key_enforced(rss.RUNS_TABLE_NAME, rss._RUN_KEY) is True
    assert st.open_legs([_leg("A"), _leg("B", mult=2.0)], opened_at=T0) == 1


def test_a_legacy_table_without_the_unique_key_is_still_idempotent(tmp_path):
    path = _old_table_db(tmp_path)  # built without the UniqueConstraint
    st = RuleShadowStore(f"sqlite:///{path}")
    assert st.open_legs([_leg("A", sym="NEW")], opened_at=T0) == 1
    assert st._unique_key_enforced(rss.TABLE_NAME, rss._LEG_KEY) is False
    assert st.open_legs([_leg("A", sym="NEW")], opened_at=T0) == 0
    assert len(st.read_frame()) == 2


def test_stop_close_reason_matches_the_runner():
    from execution import rule_shadow

    assert rss.STOP_ATR_CLOSE_REASON == rule_shadow.STOP_ATR_CLOSE_REASON


# -- the bounded per-cycle ledger read ------------------------------------------------

def test_read_ledger_window_keeps_only_what_a_cycle_needs(tmp_path):
    st = _store(tmp_path)
    old = T0 - timedelta(days=30)
    st.open_legs([
        _s3leg("A", "OPEN_OLD", ts=old),                         # open: kept
        _s3leg("A", "RECENT", ts=T0),                             # entered in the window: kept
        _s3leg("A", "OLD_SIGNAL", ts=old),                        # closed on a signal long ago: dropped
        _s3leg("A", "OLD_STOP", ts=old),                          # stop close inside the cooldown: kept
        _s3leg("A", "STALE_STOP", ts=old),                        # stop close before the cooldown: dropped
        _s3leg("A", "HELD", ts=old),                              # closed, but symbol held: kept
        _leg("A", sym="OTHER_STUDY", ts=T0),                      # another study: dropped
    ], opened_at=T0)
    frame = st.read_frame().set_index("symbol")

    def close(sym, reason, when):
        st.close_leg(int(frame.loc[sym, "id"]), exit_ts=when, exit_price=90.0, close_reason=reason,
                     exit_cycle_id="x", gross_ret=-0.1, net_ret=-0.1, holding_days=1.0)

    close("OLD_SIGNAL", "signal_sell", old + timedelta(days=1))
    close("OLD_STOP", "stop_atr", T0 - timedelta(days=2))
    close("STALE_STOP", "stop_atr", T0 - timedelta(days=20))
    close("HELD", "signal_sell", old + timedelta(days=1))
    w = st.read_ledger_window(["s3_entry_rules"], entries_since=T0 - timedelta(days=1),
                              stop_closes_since=T0 - timedelta(days=5), symbols=["held"])
    assert sorted(w["symbol"]) == ["HELD", "OLD_STOP", "OPEN_OLD", "RECENT"]
    assert list(w.columns) == FRAME_COLUMNS and w["source_entry_ts"].dt.tz is not None
    # No cooldown window: stop closes are not kept for it.
    w = st.read_ledger_window(["s3_entry_rules"], entries_since=T0 - timedelta(days=1))
    assert sorted(w["symbol"]) == ["OPEN_OLD", "RECENT"]
    assert st.read_ledger_window([], entries_since=T0).empty


def test_read_ledger_window_is_strict_by_default(tmp_path, monkeypatch):
    st = _store(tmp_path)
    st.open_legs([_s3leg("A")], opened_at=T0)

    def boom(*a, **k):
        raise RuntimeError("db locked")

    monkeypatch.setattr(st, "Session", boom)
    with pytest.raises(RuntimeError):
        st.read_ledger_window(["s3_entry_rules"], entries_since=T0)
    assert st.read_ledger_window(["s3_entry_rules"], entries_since=T0, strict=False).empty


# -- F3 (execution sweep P7): guard-blocked ATR stops ------------------------------

def _old_table_without_guard_columns(tmp_path):
    """A rule_shadow_legs table as it shipped before the guard columns."""
    from sqlalchemy import Column, MetaData, Table, create_engine

    path = tmp_path / "old_guard.db"
    engine = create_engine(f"sqlite:///{path}")
    md = MetaData()
    guard = {"guard_blocked_cycles", "guard_min_price_ratio", "guard_first_blocked_at"}
    cols = [Column(c.name, c.type, primary_key=c.primary_key, nullable=c.nullable)
            for c in rss.RuleShadowLeg.__table__.columns if c.name not in guard]
    Table(rss.TABLE_NAME, md, *cols)
    md.create_all(engine)
    with engine.begin() as conn:
        conn.execute(md.tables[rss.TABLE_NAME].insert().values(
            study_id="s2_atr_stop", arm="A", symbol="OLD", source_entry_ts=T0.replace(tzinfo=None),
            source_entry_price=100.0, atr_multiple=2.5, opened_at=T0.replace(tzinfo=None),
            status="open", rows_missing_sessions=0,
        ))
    engine.dispose()
    return path


def test_migration_adds_the_guard_columns_to_an_old_table(tmp_path):
    from sqlalchemy import inspect as sa_inspect

    path = _old_table_without_guard_columns(tmp_path)
    ro = RuleShadowStore(f"sqlite:///{path}", readonly=True)
    df = ro.read_frame(strict=True)
    assert list(df.columns) == FRAME_COLUMNS and df["guard_blocked_cycles"].isna().all()
    st = RuleShadowStore(f"sqlite:///{path}")
    old_id = int(st.read_frame(strict=True)["id"].iloc[0])
    assert st.mark_guard_blocked(old_id, price_ratio=0.4, at=T0) is True
    names = [c["name"] for c in sa_inspect(st.engine).get_columns(rss.TABLE_NAME)]
    for c in ("guard_blocked_cycles", "guard_min_price_ratio", "guard_first_blocked_at"):
        assert names.count(c) == 1
    row = RuleShadowStore(f"sqlite:///{path}", readonly=True).read_frame(strict=True).iloc[0]
    assert row["guard_blocked_cycles"] == 1 and row["guard_min_price_ratio"] == pytest.approx(0.4)


def test_mark_guard_blocked_counts_keeps_the_lowest_ratio_and_first_time(tmp_path):
    st = RuleShadowStore(f"sqlite:///{tmp_path / 'g.db'}")
    st.open_legs([_leg("A"), _leg("B", mult=2.0)], opened_at=T0)
    df = st.read_frame(strict=True).set_index("arm")
    a, b = int(df.loc["A", "id"]), int(df.loc["B", "id"])
    assert pd.isna(df.loc["A", "guard_blocked_cycles"])  # never blocked -> NULL, not 0
    assert st.mark_guard_blocked(a, price_ratio=0.45, at=T0)
    assert st.mark_guard_blocked(a, price_ratio=0.30, at=T0 + timedelta(hours=1))
    assert st.mark_guard_blocked(a, price_ratio=0.40, at=T0 + timedelta(hours=2))
    for bad in (None, float("nan"), float("inf"), 0.0, -1.0, "x"):
        assert st.mark_guard_blocked(a, price_ratio=bad, at=T0) is False
    df = st.read_frame(strict=True).set_index("arm")
    assert df.loc["A", "guard_blocked_cycles"] == 3
    assert df.loc["A", "guard_min_price_ratio"] == pytest.approx(0.30)
    assert df.loc["A", "guard_first_blocked_at"] == pd.Timestamp(T0)
    assert df.loc["A", "status"] == "open" and pd.isna(df.loc["A", "close_reason"])
    assert pd.isna(df.loc["B", "guard_blocked_cycles"])
    # Closed legs are never touched.
    assert st.close_leg(b, exit_ts=T0, exit_price=40.0, close_reason="signal_sell", exit_cycle_id="c",
                        gross_ret=-0.6, net_ret=-0.6, holding_days=1.0)
    assert st.mark_guard_blocked(b, price_ratio=0.4, at=T0) is False


# ── rule_shadow_deferrals (rule study S4, D2 PR 1) ─────────────────────────────

def _s4_leg(arm="A", sym="AAPL", ts=T0, **kw):
    return _leg(arm=arm, sym=sym, ts=ts, study_id="s4_extended_hours_entries", **kw)


def _deferral(sym="AAPL", ts=T0, **kw):
    d = {"study_id": "s4_extended_hours_entries", "symbol": sym, "source_entry_ts": ts,
         "decision_session": "pre", "decided_at": ts - timedelta(seconds=1), "decision_cycle_id": "c1",
         "decision_price": 100.0, "ext_spread_bps": 12.0, "target_session_date": "2026-11-24"}
    d.update(kw)
    return d


def test_open_legs_and_deferrals_writes_both_and_is_idempotent(tmp_path):
    st = _store(tmp_path)
    out = st.open_legs_and_deferrals([_s4_leg()], [_deferral()], opened_at=T0, opened_cycle_id="c1")
    assert out == {"legs": 1, "deferrals": 1}
    again = st.open_legs_and_deferrals([_s4_leg()], [_deferral()], opened_at=T0, opened_cycle_id="c1")
    assert again == {"legs": 0, "deferrals": 0}
    d = st.read_deferrals("s4_extended_hours_entries")
    assert len(d) == 1 and d.iloc[0]["status"] == rss.DEFERRAL_PENDING
    assert d.iloc[0]["b_unpriced_cycles"] == 0 and pd.isna(d.iloc[0]["b_price"])
    assert str(d["source_entry_ts"].dt.tz) == "UTC"
    assert len(st.pending_deferrals("s4_extended_hours_entries")) == 1


@pytest.mark.parametrize("bad", [{"decision_session": "regular"}, {"decided_at": None},
                                 {"target_session_date": "2026-13-40"}, {"symbol": ""}])
def test_an_unusable_deferral_writes_nothing(tmp_path, bad):
    st = _store(tmp_path)
    with pytest.raises(ValueError):
        st.open_legs_and_deferrals([_s4_leg()], [_deferral(**bad)], opened_at=T0, opened_cycle_id="c1")
    assert st.read_frame().empty and st.read_deferrals().empty


def test_a_deferral_without_its_a_leg_writes_nothing(tmp_path):
    st = _store(tmp_path)
    with pytest.raises(ValueError, match="no usable arm A leg"):
        st.open_legs_and_deferrals([_s4_leg(source_entry_price=None)], [_deferral()], opened_at=T0,
                                   opened_cycle_id="c1")
    assert st.read_frame().empty and st.read_deferrals().empty


def test_unknown_target_is_null_never_guessed_and_can_be_set_once(tmp_path):
    st = _store(tmp_path)
    st.open_legs_and_deferrals([_s4_leg()], [_deferral(target_session_date=None)], opened_at=T0,
                               opened_cycle_id="c1")
    d = st.read_deferrals().iloc[0]
    assert d["target_session_date"] is None
    assert st.set_deferral_target(int(d["id"]), "2026-11-25") is True
    assert st.set_deferral_target(int(d["id"]), "2026-11-26") is False, "never overwritten"
    assert st.read_deferrals().iloc[0]["target_session_date"] == "2026-11-25"


def test_resolve_deferral_opened_writes_the_b_leg_once(tmp_path):
    st = _store(tmp_path)
    st.open_legs_and_deferrals([_s4_leg()], [_deferral()], opened_at=T0, opened_cycle_id="c1")
    did = int(st.read_deferrals().iloc[0]["id"])
    b_at = T0 + timedelta(hours=2)
    b = _s4_leg(arm="B", source_entry_price=101.0)
    assert st.resolve_deferral(did, rss.DEFERRAL_OPENED, resolved_at=b_at, resolved_cycle_id="c9",
                               b_action_signal="BUY", b_price=101.0, b_cycle_started_at=b_at, b_leg=b) is True
    assert st.resolve_deferral(did, rss.DEFERRAL_OPENED, resolved_at=b_at, resolved_cycle_id="c9",
                               b_leg=b) is False, "idempotent"
    legs = st.read_frame().set_index("arm")
    assert legs.loc["B", "source_entry_price"] == 101.0
    assert legs.loc["B", "opened_at"] == pd.Timestamp(b_at) and legs.loc["B", "source_entry_ts"] == pd.Timestamp(T0)
    d = st.read_deferrals().iloc[0]
    assert d["status"] == rss.DEFERRAL_OPENED and d["resolved_cycle_id"] == "c9" and d["b_price"] == 101.0
    assert st.pending_deferrals("s4_extended_hours_entries").empty


def test_resolve_deferral_refuses_inconsistent_calls(tmp_path):
    st = _store(tmp_path)
    st.open_legs_and_deferrals([_s4_leg(), _s4_leg(sym="MSFT")], [_deferral(), _deferral(sym="MSFT")],
                               opened_at=T0, opened_cycle_id="c1")
    ids = st.read_deferrals().set_index("symbol")["id"]
    with pytest.raises(ValueError):
        st.resolve_deferral(int(ids["AAPL"]), rss.DEFERRAL_OPENED, resolved_at=T0)  # no B leg
    with pytest.raises(ValueError):
        st.resolve_deferral(int(ids["AAPL"]), rss.DEFERRAL_CANCELLED, resolved_at=T0, b_leg=_s4_leg(arm="B"))
    with pytest.raises(ValueError):
        st.resolve_deferral(int(ids["AAPL"]), "pending", resolved_at=T0)
    with pytest.raises(ValueError, match="another entry"):
        st.resolve_deferral(int(ids["AAPL"]), rss.DEFERRAL_OPENED, resolved_at=T0,
                            b_leg=_s4_leg(arm="B", sym="MSFT"))
    assert set(st.read_deferrals()["status"]) == {rss.DEFERRAL_PENDING}
    assert set(st.read_frame()["arm"]) == {"A"}


def test_a_failing_b_leg_insert_rolls_the_resolution_back(tmp_path, monkeypatch):
    st = _store(tmp_path)
    st.open_legs_and_deferrals([_s4_leg()], [_deferral()], opened_at=T0, opened_cycle_id="c1")
    did = int(st.read_deferrals().iloc[0]["id"])

    def boom(self, conn, rows):
        raise RuntimeError("disk full")

    monkeypatch.setattr(RuleShadowStore, "_insert_legs", boom)
    with pytest.raises(RuntimeError):
        st.resolve_deferral(did, rss.DEFERRAL_OPENED, resolved_at=T0, b_leg=_s4_leg(arm="B"))
    assert st.read_deferrals().iloc[0]["status"] == rss.DEFERRAL_PENDING


def test_bump_deferral_unpriced_counts_pending_rows_only(tmp_path):
    st = _store(tmp_path)
    st.open_legs_and_deferrals([_s4_leg()], [_deferral()], opened_at=T0, opened_cycle_id="c1")
    did = int(st.read_deferrals().iloc[0]["id"])
    assert st.bump_deferral_unpriced(did) and st.bump_deferral_unpriced(did)
    assert st.read_deferrals().iloc[0]["b_unpriced_cycles"] == 2
    st.resolve_deferral(did, rss.DEFERRAL_B_UNPRICED, resolved_at=T0)
    assert st.bump_deferral_unpriced(did) is False


def test_legs_for_entries_reads_exact_keys_whatever_the_status(tmp_path):
    st = _store(tmp_path)
    st.open_legs_and_deferrals([_s4_leg(), _s4_leg(ts=T0 + timedelta(days=1))], [], opened_at=T0,
                               opened_cycle_id="c1")
    leg_id = int(st.read_frame().iloc[0]["id"])
    st.close_leg(leg_id, exit_ts=T0, exit_price=99.0, close_reason="signal_sell", exit_cycle_id="c2",
                 gross_ret=None, net_ret=None, holding_days=None)
    got = st.legs_for_entries("s4_extended_hours_entries", "A", [("aapl", T0)])
    assert len(got) == 1 and got.iloc[0]["status"] == "closed"
    assert st.legs_for_entries("s4_extended_hours_entries", "B", [("AAPL", T0)]).empty
    assert st.legs_for_entries("s4_extended_hours_entries", "A", []).empty


def test_deferrals_read_without_the_table_is_empty_and_readonly(tmp_path):
    ro = _store(tmp_path, name="none.db", readonly=True)
    assert ro.read_deferrals().empty and list(ro.read_deferrals().columns) == rss.DEFERRAL_COLUMNS


# ── rule_shadow_sizing (rule study S6, D2 S6 PR 1) ─────────────────────────────

def _s6_leg(arm="A", sym="AAPL", ts=T0, **kw):
    return _leg(arm=arm, sym=sym, ts=ts, study_id="s6_sizing", **kw)


def _sizing(sym="AAPL", ts=T0, **kw):
    d = {"study_id": "s6_sizing", "symbol": sym, "source_entry_ts": ts, "decision_id": 7,
         "decision_cycle_id": "c1", "decided_at": ts - timedelta(seconds=1), "session": "regular",
         "kelly_target": 0.03, "sizing_source": "kelly", "regime_multiplier": 0.8, "w_a": 0.03,
         "probe_setting": 0.01, "w_b": 0.0, "w_b_reason": "vol_unmeasured", "floor_on": True,
         "snapshot_weight": 0.03, "atr_multiple_at_open": 2.5, "sizing_path": "aggregate_kelly_5th_pct"}
    d.update(kw)
    return d


def test_open_legs_and_sizing_writes_both_and_is_idempotent(tmp_path):
    st = _store(tmp_path)
    legs = [_s6_leg("A", weight=0.03), _s6_leg("B", weight=0.0)]
    out = st.open_legs_and_sizing(legs, [_sizing()], opened_at=T0, opened_cycle_id="c1")
    assert out == {"legs": 2, "sizing": 1}
    again = st.open_legs_and_sizing(legs, [_sizing(w_a=0.5)], opened_at=T0 + timedelta(minutes=1),
                                    opened_cycle_id="c2")
    assert again == {"legs": 0, "sizing": 0}, "write-once: the first weights stay"
    df = st.read_sizing("s6_sizing")
    assert list(df.columns) == rss.SIZING_COLUMNS and len(df) == 1
    r = df.iloc[0]
    assert r["w_a"] == 0.03 and r["w_b"] == 0.0, "a legitimate w_B = 0 is stored"
    assert r["w_b_reason"] == "vol_unmeasured" and bool(r["floor_on"]) is True and int(r["decision_id"]) == 7
    assert str(df["source_entry_ts"].dt.tz) == "UTC" and r["source_entry_ts"] == pd.Timestamp(T0)
    legs_df = st.read_frame(study_id="s6_sizing").set_index("arm")
    assert legs_df.loc["A", "weight"] == 0.03 and pd.isna(legs_df.loc["B", "weight"])
    assert st.read_sizing("other").empty


@pytest.mark.parametrize("bad", [
    {"w_a": 0.0}, {"w_a": None}, {"w_a": float("nan")}, {"w_b": -0.01}, {"w_b": None},
    {"probe_setting": 0.0}, {"sizing_source": "manual"}, {"sizing_source": None},
    {"session": "closed"}, {"decided_at": None}, {"symbol": ""},
])
def test_an_unusable_sizing_row_writes_nothing(tmp_path, bad):
    st = _store(tmp_path)
    with pytest.raises(ValueError):
        st.open_legs_and_sizing([_s6_leg("A"), _s6_leg("B")], [_sizing(**bad)], opened_at=T0,
                                opened_cycle_id="c1")
    assert st.read_frame().empty and st.read_sizing().empty


@pytest.mark.parametrize("legs", [[], [_s6_leg("A")], [_s6_leg("B")], [_s6_leg("A"), _s6_leg("B", sym="MSFT")]])
def test_a_sizing_row_without_both_legs_writes_nothing(tmp_path, legs):
    st = _store(tmp_path)
    with pytest.raises(ValueError, match="no usable arm"):
        st.open_legs_and_sizing(legs, [_sizing()], opened_at=T0, opened_cycle_id="c1")
    assert st.read_frame().empty and st.read_sizing().empty


def test_a_failing_sizing_insert_rolls_the_legs_back(tmp_path, monkeypatch):
    st = _store(tmp_path)
    real = RuleShadowStore._insert_ignore

    def boom(self, conn, table, values, key_cols):
        if table.name == rss.SIZING_TABLE_NAME:
            raise RuntimeError("disk full")
        return real(self, conn, table, values, key_cols)

    monkeypatch.setattr(RuleShadowStore, "_insert_ignore", boom)
    with pytest.raises(RuntimeError):
        st.open_legs_and_sizing([_s6_leg("A"), _s6_leg("B")], [_sizing()], opened_at=T0, opened_cycle_id="c1")
    assert st.read_frame().empty


def test_sizing_read_without_the_table_is_empty_strict_raises_on_error(tmp_path, monkeypatch):
    ro = _store(tmp_path, name="none.db", readonly=True)
    got = ro.read_sizing(strict=False)
    assert got.empty and list(got.columns) == rss.SIZING_COLUMNS
    # A database without the sizing table yet (an older one): empty, even strict.
    import sqlite3

    sqlite3.connect(tmp_path / "old.db").execute("CREATE TABLE t (x INTEGER)").connection.close()
    assert _store(tmp_path, name="old.db", readonly=True).read_sizing().empty
    st = _store(tmp_path)
    st.open_legs_and_sizing([_s6_leg("A"), _s6_leg("B")], [_sizing()], opened_at=T0, opened_cycle_id="c1")

    def broken(*a, **k):
        raise RuntimeError("db gone")

    monkeypatch.setattr(st, "Session", broken)
    with pytest.raises(RuntimeError):
        st.read_sizing("s6_sizing")
    assert st.read_sizing("s6_sizing", strict=False).empty
