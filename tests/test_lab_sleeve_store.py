"""Tests for execution/lab_sleeve_store.py: the lab sleeves' daily marks and
replay-twin rows live only in the separate paper-lab database (the root
conftest redirects it per test), append-only, one row per sleeve and session."""
from __future__ import annotations

import math

import pytest
from sqlalchemy import inspect

from execution import lab_sleeve_store as store_mod
from execution import paper_lab_ledger


def _mark(sid="lab/l1_momentum/raw", day="2027-01-04", nav=5000.0):
    return {"sleeve_id": sid, "session_date": day, "nav": nav, "market_value": 4990.0, "cash": nav - 4990.0,
            "realized_pnl": 0.0, "income_pnl": 0.0, "n_positions": 100, "source": "test"}


def test_tables_land_in_the_redirected_lab_db_only():
    assert store_mod.insert_marks([_mark()]) == 1
    assert store_mod.insert_replay_days([{"sleeve_id": "lab/l1_momentum/raw", "session_date": "2027-01-04",
                                          "net_return": -0.001}]) == 1
    lab = paper_lab_ledger.open_lab_store(readonly=True)
    try:
        url = str(lab.engine.url)
        assert "pytest_isolated_paper_lab" in url or "session_paper_lab" in url
        names = set(inspect(lab.engine).get_table_names())
        assert {"lab_sleeve_marks", "lab_replay_days"} <= names
    finally:
        lab.release()
    from data.paper_account_store import PaperAccountStore

    main = PaperAccountStore()
    try:
        assert not {"lab_sleeve_marks", "lab_replay_days"} & set(inspect(main.engine).get_table_names())
    finally:
        main.release()


def test_own_metadata_never_on_the_main_base():
    from data.paper_account_store import Base

    assert "lab_sleeve_marks" not in Base.metadata.tables
    assert "lab_replay_days" not in Base.metadata.tables


def test_insert_if_absent_never_overwrites():
    assert store_mod.insert_marks([_mark(nav=5000.0)]) == 1
    assert store_mod.insert_marks([_mark(nav=9999.0), _mark(day="2027-01-05", nav=5010.0)]) == 1
    rows = store_mod.read_marks(["lab/l1_momentum/raw"])
    assert [(r["session_date"], r["nav"]) for r in rows] == [("2027-01-04", 5000.0), ("2027-01-05", 5010.0)]


def test_refuses_non_lab_ids_and_non_finite_values():
    with pytest.raises(ValueError):
        store_mod.insert_marks([_mark(sid="main_pipeline")])
    with pytest.raises(ValueError):
        store_mod.insert_marks([_mark(nav=math.nan)])
    with pytest.raises(ValueError):
        store_mod.insert_replay_days([{"sleeve_id": "lab/control/random", "session_date": "2027-01-04",
                                       "net_return": float("inf")}])


def test_ledger_disabled_writes_nothing(monkeypatch):
    from settings import settings

    monkeypatch.setattr(settings, "PAPER_LAB_LEDGER_ENABLED", False)
    assert store_mod.insert_marks([_mark()]) is None
    assert store_mod.read_marks(["lab/l1_momentum/raw"]) == []
