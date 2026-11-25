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
