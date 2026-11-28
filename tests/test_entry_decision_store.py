"""Tests for data/entry_decision_store.py (entry-decision log, PR-A)."""
from __future__ import annotations

from datetime import datetime, timezone

import pandas as pd
import pytest

from data.entry_decision_store import (
    FRAME_COLUMNS,
    OUTCOME_SKIPPED,
    OUTCOME_TAKEN,
    REASON_SUBMITTED,
    EntryDecision,
    EntryDecisionRecorder,
    EntryDecisionStore,
)

T0 = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)


def _store(tmp_path, name="ed.db", **kw):
    return EntryDecisionStore(f"sqlite:///{tmp_path / name}", **kw)


def _rec(cycle="c1", at=T0):
    return EntryDecisionRecorder(cycle, at)


def _taken(sym, **kw):
    return EntryDecision(sym, OUTCOME_TAKEN, REASON_SUBMITTED, **kw)


def _skipped(sym, reason="kelly_zero", **kw):
    return EntryDecision(sym, OUTCOME_SKIPPED, reason, **kw)


def test_round_trip(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    r.record(_taken("aapl", sector="Tech", signal="BUY", rule_value=0.4, threshold=0.3,
                    kelly_target=0.02, sizing_source="kelly", decision_price=190.5,
                    price_source="fmp", fill_price=190.6))
    r.record(_skipped("msft", detail="x"))
    assert st.write_cycle(r) == 2
    df = st.read_frame()
    assert list(df.columns) == FRAME_COLUMNS
    a = df[df.symbol == "AAPL"].iloc[0]
    assert a.outcome == "taken" and a.reason == "submitted" and a.strategy_id == "main_pipeline"
    assert a.decision_price == pytest.approx(190.5) and a.fill_price == pytest.approx(190.6)
    assert a.trading_date == "2026-11-23" and a.cycle_id == "c1"
    assert pd.isna(a.fwd_ret_5d) and a.fill_status is None
    m = df[df.symbol == "MSFT"].iloc[0]
    assert m.outcome == "skipped" and m.reason == "kelly_zero" and pd.isna(m.fill_price)


def test_recorder_replace_and_order():
    r = _rec()
    r.record(_taken("a"))
    r.record(_taken("b"))
    r.record(_skipped("A", reason="withheld"))  # replaces a, upper-cased
    assert len(r) == 2
    ds = r.decisions()
    assert [d.symbol for d in ds] == ["A", "B"]
    assert ds[0].outcome == OUTCOME_SKIPPED and ds[0].reason == "withheld"


def test_counts():
    r = _rec()
    r.record(_taken("a"))
    r.record(_taken("b"))
    r.record(_skipped("c", reason="r1"))
    r.record(_skipped("d", reason="r1"))
    r.record(_skipped("e", reason="r2"))
    assert r.counts() == {"taken": 2, "skipped:r1": 2, "skipped:r2": 1}


def test_write_cycle_idempotent(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    r.record(_taken("a"))
    r.record(_skipped("b"))
    assert st.write_cycle(r) == 2
    assert st.write_cycle(r) == 0
    r2 = _rec("c2")
    r2.record(_taken("a"))
    r2.record(_taken("c"))
    assert st.write_cycle(r2) == 2  # new cycle id
    assert len(st.read_frame()) == 4
    assert st.write_cycle(_rec("empty")) == 0


def test_nonfinite_floats_stored_null(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    r.record(_skipped("a", rule_value=float("nan"), threshold=float("inf"),
                      kelly_target=None, decision_price=float("-inf"), fill_price="bad"))
    st.write_cycle(r)
    row = st.read_frame().iloc[0]
    for c in ("rule_value", "threshold", "kelly_target", "decision_price", "fill_price"):
        assert pd.isna(row[c]), c


def test_detail_truncated(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    r.record(_skipped("a", detail="x" * 1000))
    st.write_cycle(r)
    assert len(st.read_frame().iloc[0].detail) == 256


def test_trading_date_et_midnight_boundary(tmp_path):
    st = _store(tmp_path)
    r = _rec("c_early", datetime(2026, 11, 24, 3, 30, tzinfo=timezone.utc))
    r.record(_taken("a"))
    st.write_cycle(r)
    r2 = _rec("c_late", datetime(2026, 11, 24, 6, 0, tzinfo=timezone.utc))
    r2.record(_taken("a"))
    st.write_cycle(r2)
    df = st.read_frame().set_index("cycle_id")
    assert df.loc["c_early", "trading_date"] == "2026-11-23"
    assert df.loc["c_late", "trading_date"] == "2026-11-24"


def test_update_fill_partial_and_no_overwrite_with_none(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    r.record(_taken("a", decision_price=10.0))
    st.write_cycle(r)
    rid = int(st.read_frame().iloc[0].id)
    when = datetime(2026, 12, 1, 12, 0, tzinfo=timezone.utc)
    st.update_fill(rid, fwd={5: 0.02}, spy={5: 0.01}, fill_status="pending", filled_at=when)
    row = st.read_frame().iloc[0]
    assert row.fwd_ret_5d == pytest.approx(0.02) and row.spy_ret_5d == pytest.approx(0.01)
    assert pd.isna(row.fwd_ret_10d) and pd.isna(row.spy_ret_20d)
    assert row.fill_status == "pending"
    # None / NaN must not wipe the stored 5d value; 10d gets set
    st.update_fill(rid, fwd={5: None, 10: 0.03}, spy={5: float("nan")}, fill_status="partial", filled_at=when)
    row = st.read_frame().iloc[0]
    assert row.fwd_ret_5d == pytest.approx(0.02) and row.spy_ret_5d == pytest.approx(0.01)
    assert row.fwd_ret_10d == pytest.approx(0.03)
    assert row.fill_status == "partial"


def test_pending_fills_excludes_final(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    for s in "abc":
        r.record(_taken(s, decision_price=1.0))
    st.write_cycle(r)
    ids = {row.symbol: int(row.id) for row in st.read_frame().itertuples()}
    when = datetime(2026, 12, 1, tzinfo=timezone.utc)
    st.update_fill(ids["A"], fwd={5: 0.1}, spy={5: 0.1}, fill_status="complete", filled_at=when)
    st.update_fill(ids["B"], fwd={5: 0.1}, spy={5: 0.1}, fill_status="pending", filled_at=when)
    p = st.pending_fills()
    assert set(p.symbol) == {"B", "C"}
    assert list(p.columns[:5]) == ["id", "trading_date", "symbol", "decision_price", "outcome"]
    assert "fwd_ret_20d" in p.columns and "spy_ret_5d" in p.columns


def test_read_frame_missing_db_returns_empty_with_columns(tmp_path):
    st = EntryDecisionStore(f"sqlite:///{tmp_path / 'never_created.db'}", readonly=True)
    df = st.read_frame()
    assert df.empty and list(df.columns) == FRAME_COLUMNS
    assert st.pending_fills().empty


def test_read_frame_filters(tmp_path):
    st = _store(tmp_path)
    r = _rec("c1", datetime(2026, 11, 20, 15, tzinfo=timezone.utc))
    r.record(_taken("a"))
    st.write_cycle(r)
    r2 = EntryDecisionRecorder("c2", T0, strategy_id="other")
    r2.record(_taken("b"))
    st.write_cycle(r2)
    assert set(st.read_frame().symbol) == {"A"}
    assert set(st.read_frame(strategy_id=None).symbol) == {"A", "B"}
    assert st.read_frame(since_trading_date="2026-11-23", strategy_id=None).symbol.tolist() == ["B"]


def test_recorder_never_raises_on_garbage():
    r = _rec()
    r.record(EntryDecision(None, "taken", "submitted"))  # type: ignore[arg-type]
    r.record(None)  # type: ignore[arg-type]
    r.record(object())  # type: ignore[arg-type]
    assert len(r) == 0
    assert r.counts() == {}


def test_bare_store_isolated_by_conftest(tmp_path):
    from settings import settings

    st = EntryDecisionStore()
    url = str(st.engine.url)
    assert str(tmp_path) in url
    assert str(settings.LOCAL_DATA_ROOT) not in url


def test_rule_columns_round_trip(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    r.record(_skipped("a", roc_20=0.35, rule_runup="runup_gate", rule_earnings=None,
                      rule_cooldown="off", rule_caps="error"))
    r.record(_taken("b", roc_20=float("nan")))
    st.write_cycle(r)
    df = st.read_frame().set_index("symbol")
    for c in ("roc_20", "rule_runup", "rule_earnings", "rule_cooldown", "rule_caps"):
        assert c in df.columns
    a = df.loc["A"]
    assert a.roc_20 == pytest.approx(0.35)
    assert a.rule_runup == "runup_gate" and a.rule_cooldown == "off" and a.rule_caps == "error"
    assert a.rule_earnings is None  # passed
    b = df.loc["B"]
    assert pd.isna(b.roc_20) and b.rule_runup is None and b.rule_cooldown is None


def test_effective_weight_and_regime_multiplier_round_trip(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    r.record(_taken("a", kelly_target=0.04, effective_weight=0.01, regime_multiplier=0.5))
    r.record(_taken("b", kelly_target=float("nan"), effective_weight=float("inf"), regime_multiplier=None))
    st.write_cycle(r)
    df = st.read_frame().set_index("symbol")
    assert "effective_weight" in FRAME_COLUMNS and "regime_multiplier" in FRAME_COLUMNS
    a = df.loc["A"]
    assert a.kelly_target == pytest.approx(0.04)
    assert a.effective_weight == pytest.approx(0.01) and a.regime_multiplier == pytest.approx(0.5)
    b = df.loc["B"]
    for c in ("kelly_target", "effective_weight", "regime_multiplier"):
        assert pd.isna(b[c]), c  # missing/NaN/inf -> NULL, never 0


def test_record_accepts_keyword_fields_and_ignores_unknown():
    r = _rec()
    r.record(symbol="x", outcome=OUTCOME_TAKEN, reason=REASON_SUBMITTED, effective_weight=0.02,
             regime_multiplier=1.0, not_a_field=123)
    r.record(_skipped("y"), effective_weight=0.03)  # keyword overrides the decision
    ds = {d.symbol: d for d in r.decisions()}
    assert ds["X"].effective_weight == 0.02 and ds["X"].regime_multiplier == 1.0
    assert ds["Y"].effective_weight == 0.03 and ds["Y"].reason == "kelly_zero"
    r.record(symbol="z")  # missing required fields -> ignored, never raises
    assert len(r) == 2


def test_existing_table_is_migrated_idempotently(tmp_path):
    import sqlite3

    path = tmp_path / "old.db"
    con = sqlite3.connect(path)
    # the table as first shipped: no effective_weight / regime_multiplier
    con.execute(
        "CREATE TABLE entry_decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, cycle_id VARCHAR(64) NOT NULL, "
        "decided_at DATETIME NOT NULL, trading_date VARCHAR(10), symbol VARCHAR(32), strategy_id VARCHAR(64), "
        "sector VARCHAR(64), signal VARCHAR(32), outcome VARCHAR(16) NOT NULL, reason VARCHAR(96) NOT NULL, "
        "detail VARCHAR(256), rule_value FLOAT, threshold FLOAT, kelly_target FLOAT, sizing_source VARCHAR(16), "
        "decision_price FLOAT, price_source VARCHAR(32), fill_price FLOAT, roc_20 FLOAT, rule_runup VARCHAR(64), "
        "rule_earnings VARCHAR(64), rule_cooldown VARCHAR(64), rule_caps VARCHAR(64), fwd_ret_5d FLOAT, "
        "fwd_ret_10d FLOAT, fwd_ret_20d FLOAT, spy_ret_5d FLOAT, spy_ret_10d FLOAT, spy_ret_20d FLOAT, "
        "fill_status VARCHAR(32), filled_at DATETIME, written_at DATETIME NOT NULL, "
        "CONSTRAINT uq_entry_decisions_cycle_symbol UNIQUE (cycle_id, symbol, strategy_id))")
    con.execute("INSERT INTO entry_decisions (cycle_id, decided_at, trading_date, symbol, strategy_id, outcome, "
                "reason, kelly_target, written_at) VALUES ('old', '2026-11-20 15:00:00', '2026-11-20', 'OLD', "
                "'main_pipeline', 'taken', 'submitted', 0.05, '2026-11-20 15:00:00')")
    con.commit()
    con.close()
    url = f"sqlite:///{path}"
    # a read-only store on the unmigrated table still reads (new columns as NULL)
    ro = EntryDecisionStore(url, readonly=True).read_frame()
    assert list(ro.columns) == FRAME_COLUMNS and len(ro) == 1 and pd.isna(ro.iloc[0].effective_weight)
    st = EntryDecisionStore(url)
    EntryDecisionStore(url)  # second init: no error, no duplicate column
    con = sqlite3.connect(path)
    cols = [r[1] for r in con.execute("PRAGMA table_info(entry_decisions)")]
    con.close()
    assert cols.count("effective_weight") == 1 and cols.count("regime_multiplier") == 1
    r = _rec()
    r.record(_taken("new", effective_weight=0.01, regime_multiplier=0.8))
    st.write_cycle(r)
    df = st.read_frame().set_index("symbol")
    assert pd.isna(df.loc["OLD", "effective_weight"]) and df.loc["OLD", "kelly_target"] == pytest.approx(0.05)
    assert df.loc["NEW", "effective_weight"] == pytest.approx(0.01)
    assert df.loc["NEW", "regime_multiplier"] == pytest.approx(0.8)


def test_migration_tolerates_a_concurrent_writer_adding_the_columns(tmp_path, monkeypatch):
    # Check-then-ALTER race: our inspect predates another process's ALTER,
    # so our ALTER hits "duplicate column"; a re-inspect shows it is there.
    st = _store(tmp_path)  # table fully migrated already
    real = st._table_columns
    calls = []

    def stale_then_real():
        calls.append(1)
        cols = real()
        return (cols - {"effective_weight", "regime_multiplier"}) if len(calls) == 1 else cols

    monkeypatch.setattr(st, "_table_columns", stale_then_real)
    st._migrate_added_columns()  # no raise
    assert len(calls) >= 2


def test_migration_reraises_when_the_column_is_still_missing(tmp_path, monkeypatch):
    from sqlalchemy.exc import OperationalError

    st = _store(tmp_path)
    real = st._table_columns
    monkeypatch.setattr(st, "_table_columns", lambda: real() - {"effective_weight"})
    with pytest.raises(OperationalError):
        st._migrate_added_columns()


def test_update_fill_never_overwrites_a_stored_horizon(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    r.record(_taken("a"))
    st.write_cycle(r)
    rid = int(st.read_frame().iloc[0].id)
    when = datetime(2026, 12, 1, tzinfo=timezone.utc)
    st.update_fill(rid, fwd={5: 0.02}, spy={5: 0.01}, fill_status="pending", filled_at=when)
    st.update_fill(rid, fwd={5: 0.50, 10: 0.04}, spy={5: -0.3, 10: 0.0}, fill_status="pending", filled_at=when)
    row = st.read_frame().iloc[0]
    assert row.fwd_ret_5d == pytest.approx(0.02) and row.spy_ret_5d == pytest.approx(0.01)  # COALESCE(existing, new)
    assert row.fwd_ret_10d == pytest.approx(0.04) and row.spy_ret_10d == pytest.approx(0.0)


def test_pending_fills_takes_no_horizon_argument(tmp_path):
    import inspect

    st = _store(tmp_path)
    assert list(inspect.signature(st.pending_fills).parameters) == []


def test_rule_regime_and_hmm_probability_round_trip(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    r.record(_taken("a", rule_regime="hmm_regime", hmm_risk_on_probability=0.31))
    r.record(_taken("b", rule_regime=None, hmm_risk_on_probability=float("nan")))
    r.record(_skipped("c", rule_regime="unavailable", hmm_risk_on_probability=None))
    r.record(_taken("d", hmm_risk_on_probability=float("inf")))
    st.write_cycle(r)
    df = st.read_frame().set_index("symbol")
    assert "rule_regime" in FRAME_COLUMNS and "hmm_risk_on_probability" in FRAME_COLUMNS
    assert df.loc["A", "rule_regime"] == "hmm_regime" and df.loc["A", "hmm_risk_on_probability"] == pytest.approx(0.31)
    assert df.loc["C", "rule_regime"] == "unavailable"
    for sym in ("B", "C", "D"):  # NaN / None / inf -> NULL, never 0
        assert pd.isna(df.loc[sym, "hmm_risk_on_probability"]), sym
    assert pd.isna(df.loc["B", "rule_regime"]) and pd.isna(df.loc["D", "rule_regime"])


def test_rule_regime_is_clipped_and_recorder_keywords(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    r.record(symbol="x", outcome=OUTCOME_TAKEN, reason=REASON_SUBMITTED, rule_regime="r" * 200,
             hmm_risk_on_probability=0.5)
    st.write_cycle(r)
    row = st.read_frame().iloc[0]
    assert len(row.rule_regime) == 64 and row.hmm_risk_on_probability == pytest.approx(0.5)


def test_new_columns_migrate_onto_an_existing_table(tmp_path):
    import sqlite3

    path = tmp_path / "pre_s3.db"
    con = sqlite3.connect(path)
    # the table as it stood before S3: effective_weight/regime_multiplier present, the two new columns absent
    con.execute(
        "CREATE TABLE entry_decisions (id INTEGER PRIMARY KEY AUTOINCREMENT, cycle_id VARCHAR(64) NOT NULL, "
        "decided_at DATETIME NOT NULL, trading_date VARCHAR(10), symbol VARCHAR(32), strategy_id VARCHAR(64), "
        "sector VARCHAR(64), signal VARCHAR(32), outcome VARCHAR(16) NOT NULL, reason VARCHAR(96) NOT NULL, "
        "detail VARCHAR(256), rule_value FLOAT, threshold FLOAT, kelly_target FLOAT, effective_weight FLOAT, "
        "regime_multiplier FLOAT, sizing_source VARCHAR(16), "
        "decision_price FLOAT, price_source VARCHAR(32), fill_price FLOAT, roc_20 FLOAT, rule_runup VARCHAR(64), "
        "rule_earnings VARCHAR(64), rule_cooldown VARCHAR(64), rule_caps VARCHAR(64), fwd_ret_5d FLOAT, "
        "fwd_ret_10d FLOAT, fwd_ret_20d FLOAT, spy_ret_5d FLOAT, spy_ret_10d FLOAT, spy_ret_20d FLOAT, "
        "fill_status VARCHAR(32), filled_at DATETIME, written_at DATETIME NOT NULL, "
        "CONSTRAINT uq_entry_decisions_cycle_symbol UNIQUE (cycle_id, symbol, strategy_id))")
    con.execute("INSERT INTO entry_decisions (cycle_id, decided_at, trading_date, symbol, strategy_id, outcome, "
                "reason, written_at) VALUES ('old', '2026-11-20 15:00:00', '2026-11-20', 'OLD', "
                "'main_pipeline', 'taken', 'submitted', '2026-11-20 15:00:00')")
    con.commit()
    con.close()
    url = f"sqlite:///{path}"
    ro = EntryDecisionStore(url, readonly=True).read_frame()  # unmigrated read-only: new columns read as NULL
    assert list(ro.columns) == FRAME_COLUMNS and pd.isna(ro.iloc[0].rule_regime)
    st = EntryDecisionStore(url)
    EntryDecisionStore(url)  # idempotent second init
    con = sqlite3.connect(path)
    cols = [r[1] for r in con.execute("PRAGMA table_info(entry_decisions)")]
    con.close()
    assert cols.count("rule_regime") == 1 and cols.count("hmm_risk_on_probability") == 1
    r = _rec()
    r.record(_taken("new", rule_regime="macro_kill_switch", hmm_risk_on_probability=0.9))
    st.write_cycle(r)
    df = st.read_frame().set_index("symbol")
    assert pd.isna(df.loc["OLD", "rule_regime"]) and pd.isna(df.loc["OLD", "hmm_risk_on_probability"])
    assert df.loc["NEW", "rule_regime"] == "macro_kill_switch"
    assert df.loc["NEW", "hmm_risk_on_probability"] == pytest.approx(0.9)


def test_read_frame_strict_raises_where_lenient_returns_empty(tmp_path):
    st = EntryDecisionStore(f"sqlite:///{tmp_path / 'never_created.db'}", readonly=True)
    assert st.read_frame().empty  # lenient: honest empty frame
    with pytest.raises(Exception):
        st.read_frame(strict=True)  # strict: the unreadable log is distinguishable from an empty one
    ok = _store(tmp_path, name="ok.db")
    assert ok.read_frame(strict=True).empty


# ── ext_spread_bps and taken_decisions (rule study S4, D2 PR 1) ───────────────

def test_ext_spread_bps_round_trips_and_missing_stays_null(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    r.record(_taken("ext", session="pre", decision_price=10.0, price_source="ext_ask", ext_spread_bps=17.5))
    r.record(_taken("reg", session="regular", decision_price=10.0))
    r.record(_taken("bad", session="post", ext_spread_bps=float("nan")))
    st.write_cycle(r)
    df = st.read_frame().set_index("symbol")
    assert "ext_spread_bps" in FRAME_COLUMNS
    assert df.loc["EXT", "ext_spread_bps"] == pytest.approx(17.5)
    assert pd.isna(df.loc["REG", "ext_spread_bps"]) and pd.isna(df.loc["BAD", "ext_spread_bps"])


def test_ext_spread_bps_migrates_onto_an_existing_table(tmp_path):
    import sqlite3

    path = tmp_path / "pre_s4.db"
    st = EntryDecisionStore(f"sqlite:///{path}")
    del st
    con = sqlite3.connect(path)
    con.execute("ALTER TABLE entry_decisions DROP COLUMN ext_spread_bps")
    con.commit()
    con.close()
    ro = EntryDecisionStore(f"sqlite:///{path}", readonly=True).read_frame()
    assert list(ro.columns) == FRAME_COLUMNS
    EntryDecisionStore(f"sqlite:///{path}")
    EntryDecisionStore(f"sqlite:///{path}")  # idempotent second init
    con = sqlite3.connect(path)
    cols = [r[1] for r in con.execute("PRAGMA table_info(entry_decisions)")]
    con.close()
    assert cols.count("ext_spread_bps") == 1


def test_taken_decisions_filters_date_symbols_outcome_and_strategy(tmp_path):
    st = _store(tmp_path)
    r1 = _rec("c1", T0)
    r1.record(_taken("aapl", session="pre", ext_spread_bps=5.0))
    r1.record(_skipped("MSFT", session="pre"))
    st.write_cycle(r1)
    r2 = _rec("c2", T0.replace(hour=16))
    r2.record(_taken("AAPL", session="regular"))
    st.write_cycle(r2)
    r3 = EntryDecisionRecorder("c3", T0, strategy_id="module/x")
    r3.record(_taken("AAPL", session="pre"))
    st.write_cycle(r3)
    r4 = _rec("c4", datetime(2026, 11, 24, 15, 0, tzinfo=timezone.utc))
    r4.record(_taken("AAPL", session="pre"))
    st.write_cycle(r4)
    df = st.taken_decisions("2026-11-23", ["aapl", "MSFT"])
    assert list(df["cycle_id"]) == ["c1", "c2"], "taken, main_pipeline, that date, ordered by decided_at"
    assert str(df["decided_at"].dt.tz) == "UTC"
    assert df.iloc[0]["ext_spread_bps"] == pytest.approx(5.0)
    assert st.taken_decisions("2026-11-23", []).empty


def test_taken_decisions_is_strict_by_default(tmp_path):
    st = EntryDecisionStore(f"sqlite:///{tmp_path / 'never_created.db'}", readonly=True)
    with pytest.raises(Exception):
        st.taken_decisions("2026-11-23", ["AAPL"])
    assert st.taken_decisions("2026-11-23", ["AAPL"], strict=False).empty


# ── sizing_path and the S6 taken columns (rule study S6, D2 S6 PR 1) ──────────

def test_sizing_path_round_trips_and_missing_stays_null(tmp_path):
    st = _store(tmp_path)
    r = _rec()
    r.record(_taken("kel", sizing_source="kelly", effective_weight=0.03, sizing_path="aggregate_kelly_5th_pct"))
    r.record(_taken("ramp", sizing_path="vol_target_postcut_ramp"))
    r.record(_taken("none"))
    st.write_cycle(r)
    df = st.read_frame().set_index("symbol")
    assert "sizing_path" in FRAME_COLUMNS
    assert df.loc["KEL", "sizing_path"] == "aggregate_kelly_5th_pct"
    assert df.loc["RAMP", "sizing_path"] == "vol_target_postcut_ramp"
    assert df.loc["NONE", "sizing_path"] is None


def test_sizing_path_migrates_onto_an_existing_table(tmp_path):
    import sqlite3

    path = tmp_path / "pre_s6.db"
    st = EntryDecisionStore(f"sqlite:///{path}")
    del st
    con = sqlite3.connect(path)
    con.execute("ALTER TABLE entry_decisions DROP COLUMN sizing_path")
    con.commit()
    con.close()
    ro = EntryDecisionStore(f"sqlite:///{path}", readonly=True)
    assert list(ro.read_frame().columns) == FRAME_COLUMNS
    assert ro.taken_decisions("2026-11-23", ["AAPL"]).empty
    EntryDecisionStore(f"sqlite:///{path}")
    EntryDecisionStore(f"sqlite:///{path}")  # idempotent second init
    con = sqlite3.connect(path)
    cols = [r[1] for r in con.execute("PRAGMA table_info(entry_decisions)")]
    con.close()
    assert cols.count("sizing_path") == 1


def test_taken_decisions_carry_the_s6_sizing_columns(tmp_path):
    st = _store(tmp_path)
    r = _rec("c1", T0)
    r.record(_taken("AAPL", session="regular", kelly_target=0.031, effective_weight=0.03, sizing_source="kelly",
                    regime_multiplier=0.8, sizing_path="aggregate_kelly_5th_pct"))
    r.record(_taken("MSFT", session="regular", kelly_target=0.0, effective_weight=0.01, sizing_source="probe",
                    regime_multiplier=float("nan")))
    st.write_cycle(r)
    df = st.taken_decisions("2026-11-23", ["AAPL", "MSFT"]).set_index("symbol")
    for c in ("kelly_target", "effective_weight", "sizing_source", "regime_multiplier", "sizing_path"):
        assert c in df.columns
    assert df.loc["AAPL", "effective_weight"] == pytest.approx(0.03)
    assert df.loc["AAPL", "kelly_target"] == pytest.approx(0.031)
    assert df.loc["AAPL", "sizing_source"] == "kelly" and df.loc["AAPL", "sizing_path"] == "aggregate_kelly_5th_pct"
    assert df.loc["MSFT", "sizing_source"] == "probe" and pd.isna(df.loc["MSFT", "regime_multiplier"])
