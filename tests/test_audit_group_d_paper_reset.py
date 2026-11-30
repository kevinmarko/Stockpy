"""Audit group D (w056/w175): ``PaperAccountStore.reset_account`` leaves no
corporate-action income or exit state behind.

Before the fix an ACCRUED dividend survived a reset: equity read above the
starting cash, ``pay_due_dividends`` credited the old cash to the fresh account
and sleeve income kept the old amounts.
"""
from datetime import datetime

import pytest

from data.paper_account_store import (
    PaperCorporateAction,
    PaperCorporateActionEffect,
    PaperPositionExitState,
)
from db_config import session_scope
from tests.test_paper_corporate_actions import (  # noqa: F401  (autouse bridge off)
    EX,
    _no_bridge,
    _open,
    _store,
)


def _accrue(store):
    _open(store, qty=100.0, price=100.0)
    r = store.accrue_dividend("X", EX, 1.0, "2026-03-20")
    assert r["accrued"], r


def test_reset_clears_accrued_dividend_equity_payment_and_income(monkeypatch):
    store = _store(100_000.0)
    _accrue(store)
    assert store.corporate_action_income_by_strategy(["main_pipeline"]) == {"main_pipeline": pytest.approx(100.0)}

    store.reset_account(100_000.0)

    assert store.pay_due_dividends("2026-12-31") == []
    assert store.corporate_action_income_by_strategy(["main_pipeline"]) in ({}, {"main_pipeline": 0.0})
    acct = store.get_account()
    assert acct.cash == pytest.approx(100_000.0)
    monkeypatch.setattr("data.paper_account_store._fetch_stock_prices", lambda symbols: {})
    assert store.get_account().equity == pytest.approx(100_000.0)
    with session_scope(store.Session) as s:
        assert s.query(PaperCorporateActionEffect).count() == 0


def test_reset_keeps_exactly_once_markers_but_drops_exit_state():
    store = _store()
    _accrue(store)
    now = datetime(2026, 3, 2, 12, 0)
    with session_scope(store.Session) as s:
        s.add(PaperPositionExitState(strategy_id="main_pipeline", symbol="X", entry_ts=now,
                                     high_water_price=100.0, created_at=now, updated_at=now))
        assert s.query(PaperCorporateAction).count() == 1
    store.reset_account()
    with session_scope(store.Session) as s:
        assert s.query(PaperPositionExitState).count() == 0
        # The marker stays: an old ex-date must never be re-applied to a later position.
        assert s.query(PaperCorporateAction).count() == 1
    assert store.accrue_dividend("X", EX, 1.0, "2026-03-20")["accrued"] == []
