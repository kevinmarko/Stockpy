"""
tests/test_paper_account_store_concurrent_fills.py
==================================================
Two paper writers at the same moment must both keep their cash.

The Pilots API runs inside the daemon, so a Quick Trade can fill while the
pipeline is filling, each through its own ``PaperAccountStore`` on one SQLite
file. Before ``PaperAccountStore._lock_account`` both read the same balance and
the second write replaced the first one's
(docs/known_issues/paper_execution_review_2026_12.md).
"""

import sqlite3
import threading
from contextlib import closing

import pytest

from data.paper_account_store import PaperAccountStore
from db_config import session_scope
from settings import settings


@pytest.fixture
def db_path(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "FMP_PAPER_STARTING_CASH", 100000.0)
    return tmp_path / "paper.db"


def _store(db_path):
    return PaperAccountStore(db_url=f"sqlite:///{db_path}")


def _cash(db_path):
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute("SELECT cash_balance FROM paper_account WHERE id = 1").fetchone()[0]


def _qty(db_path, symbol):
    with closing(sqlite3.connect(db_path)) as conn:
        return conn.execute("SELECT qty FROM paper_positions WHERE symbol = ?", (symbol,)).fetchone()[0]


def _run_overlapping(db_path, fills):
    """Run each fill in its own thread and store, holding every fill just after
    its account read until the others got there too. With the account lock the
    others cannot get there, so the wait times out and the fills run in turn."""
    barrier = threading.Barrier(len(fills))
    results, errors = [], []

    def _one(store, args):
        try:
            real = store._already_filled

            def _held(session, client_order_id):
                try:
                    barrier.wait(timeout=1.0)
                except threading.BrokenBarrierError:
                    pass
                return real(session, client_order_id)

            store._already_filled = _held
            results.append(store.apply_fill(*args))
        except Exception as exc:  # noqa: BLE001 -- reported by the assert below
            errors.append(exc)

    # Built one after the other: only the fills overlap, not the schema setup.
    stores = [_store(db_path) for _ in fills]
    threads = [threading.Thread(target=_one, args=pair) for pair in zip(stores, fills)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)
    assert errors == []
    assert results == [True] * len(fills)


def test_simultaneous_buy_and_sell_both_move_cash(db_path):
    assert _store(db_path).apply_fill("seed", "AAPL", "buy", 100.0, 100.0, 0.0)
    assert _cash(db_path) == pytest.approx(90000.0)

    _run_overlapping(db_path, [
        ("sell-1", "AAPL", "sell", 80.0, 100.0, 0.0),
        ("buy-1", "MSFT", "buy", 30.0, 100.0, 0.0),
    ])

    assert _cash(db_path) == pytest.approx(90000.0 + 8000.0 - 3000.0)


def test_simultaneous_buys_of_one_symbol_both_count(db_path):
    assert _store(db_path).apply_fill("seed", "AAPL", "buy", 10.0, 100.0, 0.0)

    _run_overlapping(db_path, [
        ("buy-1", "AAPL", "buy", 5.0, 100.0, 0.0),
        ("buy-2", "AAPL", "buy", 7.0, 100.0, 0.0),
    ])

    assert _cash(db_path) == pytest.approx(100000.0 - 2200.0)
    assert _qty(db_path, "AAPL") == pytest.approx(22.0)


def test_lock_account_holds_the_write_lock_before_the_read(db_path):
    store = _store(db_path)
    with session_scope(store.Session) as session:
        acc = store._lock_account(session)
        assert acc.cash_balance == pytest.approx(100000.0)
        other = sqlite3.connect(db_path, timeout=0)
        try:
            with pytest.raises(sqlite3.OperationalError, match="locked"):
                other.execute("BEGIN IMMEDIATE")
        finally:
            other.close()
