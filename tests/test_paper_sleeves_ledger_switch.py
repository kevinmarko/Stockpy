"""The paper-sleeves switch plumbing and the pooled readers (PR 2).

* F9: a sleeves-ledger order's client_order_id never collides with a main one;
* the sticky marker cites the honest instants (the cycle's UTC ``now`` and the
  wall clock it was recorded at);
* the daemon-start warning when the date passed with no marker;
* readers: before the switch an absent sleeves ledger is "nothing to read",
  after it an unreadable one raises (never a main-only undercount);
* pooled readers: rows from both ledgers, tagged, main first on an exit tie
  (F4); the forward-test rows sum both ledgers; the universe keeps a rule-arm
  name held on the sleeves ledger;
* main-only readers (track record, readiness, Kelly, the transactions bridge,
  ML paper features, the paper-vs-backtest reconcile) never import the
  sleeves ledger (AST guard).
"""
from __future__ import annotations

import ast
import logging
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from data.paper_account_store import PaperAccountStore
from execution import paper_sleeves_ledger as psl
from execution import sleeve_ledgers as slg
from settings import settings

REPO = Path(__file__).resolve().parents[1]
T0 = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
T1 = datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def ledger_on(monkeypatch):
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", True)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_STARTING_CASH", 1_000_000.0)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", None)
    psl.reset_marker_cache()
    yield
    psl.reset_marker_cache()


def _main_store():
    return PaperAccountStore(f"sqlite:///{tempfile.mkdtemp(prefix='psl_switch_')}/paper.db")


def _freeze(monkeypatch, when):
    import data.paper_account_store as pas

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return when if tz is not None else when.replace(tzinfo=None)

        @classmethod
        def utcnow(cls):
            return when.replace(tzinfo=None)

    monkeypatch.setattr(pas, "datetime", _Frozen)


def _round_trip(store, sid, sym, cid, *, px_in=10.0, px_out=11.0):
    assert store.apply_fill(f"{cid}-b", sym, "buy", 1.0, px_in, 0.0, strategy_id=sid)
    assert store.apply_fill(f"{cid}-s", sym, "sell", 1.0, px_out, 0.0, strategy_id=sid)


# ---------------------------------------------------------------------------
# F9 client order ids; the marker's instants; the daemon warning
# ---------------------------------------------------------------------------

def test_sleeves_client_order_ids_never_collide_with_main():
    from execution.order_manager import make_client_order_id

    assert slg.coid_timestamp(T0, slg.MAIN) == T0
    assert slg.coid_timestamp(T0, slg.SLEEVES) == T0 + timedelta(days=366)
    args = ("forward/x", "SPY", "buy", 1.0)
    main_id = make_client_order_id(*args, timestamp=slg.coid_timestamp(T0, slg.MAIN))
    slv_id = make_client_order_id(*args, timestamp=slg.coid_timestamp(T0, slg.SLEEVES))
    assert main_id != slv_id
    # ... and the offset never lands on a main id of a later bucket in the run's life.
    later = make_client_order_id(*args, timestamp=T0 + timedelta(days=30))
    assert slv_id != later


def test_marker_cites_the_cycle_instant_and_the_wall_clock(ledger_on, monkeypatch):
    main = _main_store()
    wall = datetime(2026, 12, 7, 15, 0, 7, tzinfo=timezone.utc)
    monkeypatch.setattr(psl, "_wall_clock_utc", lambda: wall)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", "2026-12-07")
    now = datetime(2026, 12, 7, 15, 0, 1, tzinfo=timezone.utc)
    res = psl.mark_switched(now, actor="forward_test_sleeves", engine=main.engine)
    assert res["ok"], res
    m = psl.switch_marker(engine=main.engine)
    assert m["switched_at_utc"] == "2026-12-07T15:00:01+00:00"
    assert m["recorded_at_utc"] == "2026-12-07T15:00:07+00:00"
    assert m["session_date"] == "2026-12-07" and m["actor"] == "forward_test_sleeves"
    # Sticky: a later call never moves it.
    psl.mark_switched(now + timedelta(days=1), actor="module_sleeves", engine=main.engine)
    assert psl.switch_marker(engine=main.engine)["switched_at_utc"] == m["switched_at_utc"]


def test_mark_switched_refuses_before_the_date(ledger_on, monkeypatch):
    main = _main_store()
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", "2026-12-07")
    res = psl.mark_switched(datetime(2026, 12, 4, 15, tzinfo=timezone.utc), actor="x", engine=main.engine)
    assert not res["ok"] and psl.switch_marker(engine=main.engine) is None


def test_switch_overdue_warning(ledger_on, monkeypatch):
    main = _main_store()
    assert psl.switch_overdue_warning(engine=main.engine) is None          # date unset
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", "2099-01-05")
    assert psl.switch_overdue_warning(engine=main.engine) is None          # not reached
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", "2020-01-06")
    msg = psl.switch_overdue_warning(engine=main.engine)
    assert msg and "2020-01-06" in msg and "--status" in msg
    psl.mark_switched(actor="test", engine=main.engine)
    assert psl.switch_overdue_warning(engine=main.engine) is None          # recorded


def test_daemon_start_logs_the_overdue_warning(ledger_on, monkeypatch, caplog):
    from desktop.daemon_runtime import OrchestratorDaemon

    monkeypatch.setattr(psl, "switch_overdue_warning", lambda *a, **k: "SWITCH OVERDUE (test)")
    with caplog.at_level(logging.WARNING, logger="desktop.daemon_runtime"):
        OrchestratorDaemon._ensure_paper_sleeves_ledger()
    assert any("SWITCH OVERDUE (test)" in r.getMessage() and r.levelno == logging.WARNING
               for r in caplog.records)


# ---------------------------------------------------------------------------
# Readers: nothing to read before the switch, unavailable after it
# ---------------------------------------------------------------------------

def _as_main_ledger(monkeypatch, main):
    """Declare ``main``'s temp database the main paper ledger: only then do
    the pooled readers pair it with the sleeves ledger (batch review 15,
    br017; another database is read alone)."""
    monkeypatch.setattr(psl, "main_paper_database_url", lambda: main._db_url)


def test_reader_store_is_none_before_the_switch_and_raises_after(ledger_on, monkeypatch):
    main = _main_store()
    _as_main_ledger(monkeypatch, main)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", False)
    assert psl.sleeves_reader_store(main_engine=main.engine) is None
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", "2020-01-06")
    with pytest.raises(psl.SleevesLedgerUnreadable):
        psl.sleeves_reader_store(main_engine=main.engine)
    with pytest.raises(psl.SleevesLedgerUnreadable):
        psl.reader_stores(main)


# ---------------------------------------------------------------------------
# Pooled readers
# ---------------------------------------------------------------------------

def test_module_study_pools_both_ledgers_main_first_on_an_exit_tie(ledger_on, monkeypatch):
    from execution import module_sleeve_study as mss

    _freeze(monkeypatch, T1)  # after M1's registration
    main = _main_store()
    sleeves = psl.open_sleeves_store()
    sid = "module/graham_value"
    _round_trip(main, sid, "AAA", "m1")
    _round_trip(sleeves, sid, "BBB", "s1")
    rows = mss.load_rows(main, sleeves_store=sleeves)
    assert sorted((r["ledger"], r["symbol"]) for r in rows) == [("main", "AAA"), ("sleeves", "BBB")]
    trips = mss.study_trips(rows)["trips"][sid]
    # Same exit instant: main's trip first (F4), each trip keeps its ledger.
    assert [(t["ledger"], t["symbol"]) for t in trips] == [("main", "AAA"), ("sleeves", "BBB")]
    # Trade ids are per ledger: both trips survive even with equal ids.
    assert len(trips) == 2


def test_module_study_without_a_readable_sleeves_ledger_after_the_switch_fails(ledger_on, monkeypatch):
    from execution import module_sleeve_study as mss

    main = _main_store()
    _as_main_ledger(monkeypatch, main)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", False)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", "2020-01-06")
    with pytest.raises(psl.SleevesLedgerUnreadable):
        mss.load_rows(main)


def test_forward_test_rows_sum_both_ledgers(ledger_on, monkeypatch, tmp_path):
    from execution.forward_test_ids import all_sleeves
    from pilots.forward_tests import forward_test_rows

    _freeze(monkeypatch, T0)
    sid = all_sleeves()[0][0]
    main = _main_store()
    sleeves = psl.open_sleeves_store()
    assert main.apply_fill("m-b", "SPY", "buy", 2.0, 500.0, 0.0, strategy_id=sid)
    _round_trip(main, sid, "SPY", "m2", px_in=500.0, px_out=510.0)
    assert sleeves.apply_fill("s-b", "SPY", "buy", 3.0, 500.0, 0.0, strategy_id=sid)
    _round_trip(sleeves, sid, "SPY", "s2", px_in=500.0, px_out=505.0)
    out = forward_test_rows(output_dir=tmp_path, store=main, sleeves_store=sleeves)
    assert set(out["ledgers"]) == {"main", "sleeves"}
    row = next(r for r in out["sleeves"] if r["strategy_id"] == sid)
    assert row["held_qty_by_ledger"] == {"main": pytest.approx(2.0), "sleeves": pytest.approx(3.0)}
    assert row["held_qty"] == pytest.approx(5.0)
    assert row["avg_entry_price"] is None  # held on two legs: no single entry price


def test_universe_keeps_a_rule_arm_name_held_on_the_sleeves_ledger(ledger_on, monkeypatch):
    from execution.rule_arm_ids import rule_arm_id
    from execution.rule_studies import get_study
    from pipeline.advisory_inputs import _rule_arm_sleeve_symbols

    _freeze(monkeypatch, T0)
    study = get_study("s3_entry_rules")
    arm = next(iter(study.arms))
    PaperAccountStore()  # the (conftest-redirected) main ledger exists, holding nothing
    sleeves = psl.open_sleeves_store()
    assert sleeves.apply_fill("ra-1", "ZZZ", "buy", 1.0, 10.0, 0.0,
                              strategy_id=rule_arm_id(study.study_id, arm))
    out = _rule_arm_sleeve_symbols([study])
    assert "ZZZ" in out[study.study_id]


# ---------------------------------------------------------------------------
# Main-only readers never import the sleeves ledger
# ---------------------------------------------------------------------------

MAIN_ONLY = (
    "scripts/feature_freeze_status.py",   # the paper track record (main_pipeline only)
    "pilots/readiness.py",
    "sizing/kelly.py",
    "transactions_store.py",              # the model-trade ledger Kelly reads
    "ml/training_data.py",                # ML paper features
    "scripts/paper_backtest_reconcile.py",
    "pilots/sector_gap.py",
)


@pytest.mark.parametrize("rel", MAIN_ONLY)
def test_main_only_readers_never_import_the_sleeves_ledger(rel):
    path = REPO / rel
    if not path.exists():
        pytest.skip(f"{rel} not in this tree")
    tree = ast.parse(path.read_text(), filename=rel)
    for node in ast.walk(tree):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            names = [node.module or ""] + [f"{node.module}.{a.name}" for a in node.names]
        assert not any("paper_sleeves_ledger" in n or n.endswith("sleeve_ledgers") for n in names), (
            f"{rel} imports the sleeves ledger: it is a main-only reader")
