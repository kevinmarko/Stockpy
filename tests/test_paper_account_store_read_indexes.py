"""Read indexes on ``paper_orders`` / ``paper_closed_trades`` (efficiency review
2026-11, E1/E2: ``.claude/efficiency_review_2026_11_findings.md``).

The indexes may change only the query plan, never a result: every per-strategy
and "newest N" read is compared with the indexes present and dropped, on the same
rows. Also pins ``has_any_open_position`` (it selected a column that does not exist).
"""
from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text

from data.paper_account_store import (
    _READ_INDEX_DDL,
    PaperAccountStore,
    PaperClosedTrade,
    PaperOrder,
)
from db_config import session_scope

_INDEX_NAMES = (
    "ix_paper_orders_strategy_ts",
    "ix_paper_orders_ts",
    "ix_paper_closed_trades_strategy",
    "ix_paper_closed_trades_symbol_exit",
    "ix_paper_closed_trades_exit_ts",
)
_STRATS = [f"module/m{i}" for i in range(7)] + ["main_pipeline", "untagged"]
_BASE = datetime(2026, 10, 1)


def _index_names(db_file) -> set:
    con = sqlite3.connect(db_file)
    try:
        return {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    finally:
        con.close()


def _seed(store: PaperAccountStore, n_orders: int = 600) -> None:
    statuses = ["filled", "partially_filled", "rejected", "FILLED"]
    with session_scope(store.Session) as s:
        s.bulk_save_objects([
            PaperOrder(
                client_order_id=f"c{i}", symbol=f"S{i % 23}",
                side=("buy", "sell", "BUY")[i % 3], qty=1.0, filled_qty=1.0,
                filled_avg_price=10.0 + i % 7, status=statuses[i % 4],
                strategy_id=_STRATS[i % len(_STRATS)] if i % 11 else None,
                timestamp=_BASE + timedelta(minutes=37 * i),
            )
            for i in range(n_orders)
        ])
        s.bulk_save_objects([
            PaperClosedTrade(
                strategy_id=_STRATS[i % len(_STRATS)] if i % 13 else None,
                symbol=f"S{i % 17}", side="long", qty=1.0, entry_price=10.0,
                exit_price=10.0 + (i % 5 - 2) * 0.5, realized_pnl=(i % 5 - 2) * 0.5,
                close_reason="flatten", exit_ts=_BASE + timedelta(hours=3 * i),
            )
            for i in range(n_orders // 3)
        ])


def _all_reads(store: PaperAccountStore) -> dict:
    lo, hi = _BASE + timedelta(days=3), _BASE + timedelta(days=9)
    return {
        "stats": store.closed_trade_stats_by_strategy(_STRATS),
        "with_orders": sorted(store.strategies_with_orders_between(_STRATS, lo, hi)),
        "buys": [store.count_filled_buys_between(sid, lo, hi) for sid in _STRATS],
        "closed_n": [store.count_closed_trades(sid) for sid in _STRATS],
        "orders": store.get_full_orders(limit=50),
        "orders_filled": store.get_full_orders(status="filled", limit=40),
        "closed": store.get_full_closed_trades(limit=60),
        "closed_sym": [store.get_full_closed_trades(symbol=f"s{k}", limit=5) for k in range(17)],
    }


@pytest.fixture
def seeded(tmp_path):
    db_file = tmp_path / "paper.db"
    store = PaperAccountStore(db_url=f"sqlite:///{db_file}")
    _seed(store)
    return store, db_file


def test_write_mode_construction_creates_the_read_indexes(seeded):
    _store, db_file = seeded
    assert set(_INDEX_NAMES) <= _index_names(db_file)
    assert {d.split(" ON ")[0].split()[-1] for _n, d in _READ_INDEX_DDL} == set(_INDEX_NAMES)


def test_readonly_construction_creates_nothing(tmp_path):
    db_file = tmp_path / "ro.db"
    PaperAccountStore(db_url=f"sqlite:///{db_file}")  # schema
    con = sqlite3.connect(db_file)
    for name in _INDEX_NAMES:
        con.execute(f"DROP INDEX {name}")
    con.commit()
    con.close()
    PaperAccountStore(db_url=f"sqlite:///{db_file}", readonly=True)
    assert not (set(_INDEX_NAMES) & _index_names(db_file))


def test_reads_identical_with_and_without_indexes(seeded):
    store, db_file = seeded
    with_idx = _all_reads(store)
    with store.engine.begin() as conn:
        for name in _INDEX_NAMES:
            conn.execute(text(f"DROP INDEX {name}"))
    assert not (set(_INDEX_NAMES) & _index_names(db_file))
    without_idx = _all_reads(store)
    assert with_idx == without_idx
    # Non-trivial data: the comparison would be vacuous on empty results.
    assert with_idx["stats"] and with_idx["with_orders"] and any(with_idx["buys"])
    assert len(with_idx["orders"]) == 50 and len(with_idx["closed"]) == 60


def test_index_is_used_by_the_per_strategy_query(seeded):
    store, _db_file = seeded
    with store.engine.connect() as conn:
        plan = " ".join(
            str(r[-1]) for r in conn.execute(text(
                "EXPLAIN QUERY PLAN SELECT count(*) FROM paper_orders "
                "WHERE strategy_id = 'main_pipeline' AND timestamp >= '2026-10-03'"))
        )
        closed_plan = " ".join(
            str(r[-1]) for r in conn.execute(text(
                "EXPLAIN QUERY PLAN SELECT strategy_id, count(*) FROM paper_closed_trades "
                "WHERE strategy_id IN ('a', 'b') GROUP BY strategy_id"))
        )
    assert "ix_paper_orders_strategy_ts" in plan
    assert "ix_paper_closed_trades_strategy" in closed_plan


def test_legacy_orders_table_without_strategy_id_still_gets_its_indexes(tmp_path):
    """``paper_orders.strategy_id`` is added by ``_ensure_account_exists``'s
    migration, so the index must be created after it, in the same construction."""
    db_file = tmp_path / "legacy.db"
    con = sqlite3.connect(db_file)
    con.execute(
        "CREATE TABLE paper_orders (client_order_id VARCHAR(100) PRIMARY KEY, "
        "broker_order_id VARCHAR(100), symbol VARCHAR(64) NOT NULL, side VARCHAR(10) NOT NULL, "
        "qty FLOAT NOT NULL, filled_qty FLOAT NOT NULL, filled_avg_price FLOAT, "
        "status VARCHAR(20) NOT NULL, timestamp DATETIME NOT NULL)")
    con.commit()
    con.close()
    PaperAccountStore(db_url=f"sqlite:///{db_file}")
    assert "ix_paper_orders_strategy_ts" in _index_names(db_file)


def test_has_any_open_position(tmp_path):
    store = PaperAccountStore(db_url=f"sqlite:///{tmp_path / 'p.db'}")
    assert store.has_any_open_position() is False
    store.apply_fill("buy-1", "AAPL", "buy", 2.0, 100.0, strategy_id="main_pipeline")
    assert store.has_any_open_position() is True
    store.apply_fill("sell-1", "AAPL", "sell", 2.0, 101.0, strategy_id="main_pipeline")
    assert store.has_any_open_position() is False


def test_newest_closed_trades_uses_exit_ts_index_without_temp_sort(seeded):
    """get_full_closed_trades(symbol=None) is ORDER BY exit_ts DESC LIMIT n: the
    exit_ts index must serve it (no full scan + temp B-tree sort)."""
    store, _db_file = seeded
    sql = "EXPLAIN QUERY PLAN SELECT * FROM paper_closed_trades ORDER BY exit_ts DESC LIMIT 60"
    with store.engine.connect() as conn:
        plan = " | ".join(str(r[-1]) for r in conn.execute(text(sql)))
    assert "ix_paper_closed_trades_exit_ts" in plan
    assert "TEMP B-TREE" not in plan
    with store.engine.begin() as conn:
        conn.execute(text("DROP INDEX ix_paper_closed_trades_exit_ts"))
    with store.engine.connect() as conn:
        before = " | ".join(str(r[-1]) for r in conn.execute(text(sql)))
    assert "TEMP B-TREE" in before  # documents the pre-fix plan
