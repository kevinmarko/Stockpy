"""Batch review 15, br016 and br017 (paper-sleeves ledger readers, from #1617).

* br016: the S3 sleeve-legs read (``execution/rule_study_read.py``) and the
  universe's rule-arm symbol source (``pipeline/advisory_inputs.py``) merged
  entry time, fees, caps and cash key per ``(strategy_id, symbol)`` with
  ``setdefault``, main first. The same arm holding the same name on both
  ledgers then gave the sleeves leg main's values, and the universe ranked the
  name by main's older entry. Now keyed by ``(ledger, strategy_id, symbol)``.
* br017: the M1 rows (``execution/module_sleeve_study.py::load_rows``, which
  ``pilots/experiments.py`` calls), ``pilots/forward_tests.py`` and
  ``paper_sleeves_ledger.reader_stores`` added the production sleeves ledger
  even when the caller's store was on another database. Now only the main
  paper ledger pools it (``paper_sleeves_ledger.is_main_store``), the guard
  ``pilots/paper_outcomes.py`` already had.

Each test fails on the pre-fix code and passes with the fix.
"""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

from data.paper_account_store import PaperAccountStore
from execution import paper_sleeves_ledger as psl
from settings import settings

T_MAIN_A = datetime(2026, 11, 20, 15, 0, tzinfo=timezone.utc)
T_MAIN_B = datetime(2026, 11, 23, 15, 0, tzinfo=timezone.utc)
T_SLEEVES_A = datetime(2026, 11, 25, 15, 0, tzinfo=timezone.utc)


@pytest.fixture
def ledger_on(monkeypatch):
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_ENABLED", True)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_STARTING_CASH", 1_000_000.0)
    monkeypatch.setattr(settings, "PAPER_SLEEVES_LEDGER_SWITCH_DATE", None)
    psl.reset_marker_cache()
    yield
    psl.reset_marker_cache()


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


def _utc(ts):
    if ts is None:
        return None
    if isinstance(ts, str):
        ts = datetime.fromisoformat(ts)
    return ts.replace(tzinfo=timezone.utc) if ts.tzinfo is None else ts.astimezone(timezone.utc)


def _s3_arm():
    from execution.rule_arm_ids import rule_arm_id
    from execution.rule_studies import get_study
    from execution.rule_study_read import sleeve_run_arms

    study = get_study("s3_entry_rules")
    arm = sleeve_run_arms(study)[0]
    return study, arm, rule_arm_id(study.study_id, arm)


# ---------------------------------------------------------------------------
# br016: one arm, one name, held on both ledgers
# ---------------------------------------------------------------------------

def test_br15_016_sleeve_legs_keep_each_ledgers_entry_time_and_fees(ledger_on, monkeypatch):
    """Same arm and symbol open on main (legacy) and on the sleeves ledger:
    each open leg carries its own ledger's entry time and entry fees."""
    from execution.rule_study_read import SLEEVE_ENTRY_FEES_KEY, _load_sleeve_legs

    study, arm, sid = _s3_arm()
    main = PaperAccountStore()  # the conftest-redirected main ledger
    sleeves = psl.open_sleeves_store()
    _freeze(monkeypatch, T_MAIN_A)
    assert main.apply_fill("m-b", "ZZZ", "buy", 2.0, 10.0, 1.0, strategy_id=sid)
    _freeze(monkeypatch, T_SLEEVES_A)
    assert sleeves.apply_fill("s-b", "ZZZ", "buy", 3.0, 12.0, 2.5, strategy_id=sid)

    legs, err = _load_sleeve_legs(study, [])
    assert err is None
    opens = sorted((leg for leg in legs[arm] if leg["symbol"] == "ZZZ"), key=lambda g: g["qty"])
    assert [g["qty"] for g in opens] == [2.0, 3.0]
    main_leg, sleeves_leg = opens
    assert main_leg[SLEEVE_ENTRY_FEES_KEY] == pytest.approx(1.0)
    assert sleeves_leg[SLEEVE_ENTRY_FEES_KEY] == pytest.approx(2.5)  # was main's 1.0
    assert _utc(main_leg["source_entry_ts"]) == T_MAIN_A
    assert _utc(sleeves_leg["source_entry_ts"]) == T_SLEEVES_A  # was main's older time


def test_br15_016_untagged_positions_still_use_the_two_part_key():
    """A single-ledger caller (no ``ledger`` on the position) keeps the
    ``(strategy_id, SYMBOL)`` key."""
    from execution.rule_study_read import SLEEVE_ENTRY_FEES_KEY, sleeve_legs_from_rows

    study, arm, sid = _s3_arm()
    legs = sleeve_legs_from_rows(study, [], {sid: [{"symbol": "y", "qty": 1.0, "avg_entry_price": 5.0}]},
                                 {(sid, "Y"): "2026-11-26T15:00:00+00:00"}, {(sid, "Y"): 0.5},
                                 {(sid, "Y"): 2e9}, {(sid, "Y"): 20000.0})
    (leg,) = legs[arm]
    assert leg[SLEEVE_ENTRY_FEES_KEY] == 0.5 and leg["market_cap"] == 2e9 and leg["sleeve_cash"] == 20000.0
    assert leg["source_entry_ts"] == "2026-11-26T15:00:00+00:00"


def test_br15_016_universe_ranks_a_name_by_its_newer_entry_on_either_ledger(ledger_on, monkeypatch):
    """Main holds AAA (older) and BBB (newer); the sleeves ledger holds AAA
    again, newest of all. The universe's newest-first order puts AAA first
    (it used main's older AAA entry and put BBB first)."""
    from pipeline.advisory_inputs import _rule_arm_sleeve_symbols

    study, _arm, sid = _s3_arm()
    main = PaperAccountStore()
    sleeves = psl.open_sleeves_store()
    _freeze(monkeypatch, T_MAIN_A)
    assert main.apply_fill("m-a", "AAA", "buy", 1.0, 10.0, 0.0, strategy_id=sid)
    _freeze(monkeypatch, T_MAIN_B)
    assert main.apply_fill("m-b", "BBB", "buy", 1.0, 10.0, 0.0, strategy_id=sid)
    _freeze(monkeypatch, T_SLEEVES_A)
    assert sleeves.apply_fill("s-a", "AAA", "buy", 1.0, 10.0, 0.0, strategy_id=sid)

    out = _rule_arm_sleeve_symbols([study])
    assert out[study.study_id] == ["AAA", "BBB"]


# ---------------------------------------------------------------------------
# br017: a non-default database never reads the production sleeves ledger
# ---------------------------------------------------------------------------

@pytest.fixture
def sleeves_reads(monkeypatch):
    """Record every production sleeves-ledger open the readers make."""
    calls = []
    real = psl.sleeves_reader_store

    def _spy(*a, **k):
        calls.append(k)
        return real(*a, **k)

    monkeypatch.setattr(psl, "sleeves_reader_store", _spy)
    return calls


@pytest.fixture
def other_store(tmp_path):
    PaperAccountStore(f"sqlite:///{tmp_path}/other_paper.db")  # create the schema
    return PaperAccountStore(f"sqlite:///{tmp_path}/other_paper.db", readonly=True)


def _main_reader():
    """A read-only store on the (conftest-redirected) main ledger, created first."""
    PaperAccountStore()
    return PaperAccountStore(readonly=True)


def _module_trip_on_sleeves(monkeypatch):
    _freeze(monkeypatch, datetime(2026, 12, 1, 15, 0, tzinfo=timezone.utc))
    sleeves = psl.open_sleeves_store()
    sid = "module/graham_value"
    assert sleeves.apply_fill("sv-b", "QQQ", "buy", 1.0, 10.0, 0.0, strategy_id=sid)
    assert sleeves.apply_fill("sv-s", "QQQ", "sell", 1.0, 11.0, 0.0, strategy_id=sid)


def test_br15_017_is_main_database_and_store():
    assert psl.is_main_database(None) is True
    assert psl.is_main_database(psl.main_paper_database_url()) is True
    assert psl.is_main_database("sqlite:////nonexistent/other_paper.db") is False
    assert psl.is_main_database("not a url ::") is False
    assert psl.is_main_store(None) is True
    assert psl.is_main_store(object()) is False  # no resolved URL: not main


def test_br15_017_m1_rows_on_another_database_never_read_the_sleeves_ledger(
        ledger_on, monkeypatch, sleeves_reads, other_store):
    from execution import module_sleeve_study as mss

    _module_trip_on_sleeves(monkeypatch)
    assert mss.load_rows(other_store) == []
    assert sleeves_reads == []
    # Control: the default main ledger still pools the sleeves trip.
    rows = mss.load_rows(_main_reader())
    assert [(r["ledger"], r["symbol"]) for r in rows] == [("sleeves", "QQQ")]
    assert len(sleeves_reads) == 1


def test_br15_017_forward_tests_on_another_database_never_read_the_sleeves_ledger(
        ledger_on, sleeves_reads, other_store, tmp_path):
    from pilots.forward_tests import forward_test_rows

    psl.open_sleeves_store()  # the production sleeves ledger exists
    out = forward_test_rows(store=other_store, output_dir=tmp_path)
    assert sleeves_reads == []
    assert out.get("ledgers", ["main"]) == ["main"]
    forward_test_rows(store=_main_reader(), output_dir=tmp_path)
    assert len(sleeves_reads) == 1  # control: main pools it


def test_br15_017_experiments_with_a_db_url_never_read_the_sleeves_ledger(
        ledger_on, monkeypatch, sleeves_reads, other_store):
    """``compute_experiments(db_url=...)`` (M1 rows and forward tests) reads
    the caller's database alone."""
    from pilots import experiments as exp

    _module_trip_on_sleeves(monkeypatch)
    exp.compute_experiments(db_url=other_store._db_url)
    assert sleeves_reads == []


def test_br15_017_reader_stores_pool_only_the_main_ledger(ledger_on, sleeves_reads, other_store):
    psl.open_sleeves_store()
    assert [lg for lg, _s in psl.reader_stores(other_store)] == ["main"]
    assert sleeves_reads == []
    assert [lg for lg, _s in psl.reader_stores(_main_reader())] == ["main", "sleeves"]


def test_br15_017_paper_outcomes_guard_uses_the_shared_check(other_store):
    from pilots.paper_outcomes import _is_main_default

    assert _is_main_default(None) is True
    assert _is_main_default(psl.main_paper_database_url()) is True
    assert _is_main_default(other_store._db_url) is False
