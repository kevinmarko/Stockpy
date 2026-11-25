"""Regression tests: an unknown Robinhood holding is never recorded as "not held".

Backlog B5 / pipeline sweep P6, write-up
``docs/known_issues/symbol_rating_unknown_holding_recorded_not_held_2026_11.md``.

When the account snapshot fails, ``StrategyEvalStep`` writes NaN to
``Robinhood Shares``. ``_record_symbol_ratings`` used to turn that NaN into
``is_held=False`` (``float(NaN or 0.0) > 0`` is False), and
``SymbolRatingStore.get_excluded_symbols`` decides auto-drop (default on) from
the newest row's ``is_held``. So one outage cycle on top of a BAD streak made a
possibly-held symbol eligible for auto-drop.

Now the row is written with ``held_known=False`` and auto-drop treats an
unknown newest row as "keep tracking". The column is added to existing tables
by an additive ``ALTER TABLE ... ADD COLUMN``, tested here against a table
created with the old schema.

Offline: temp-file SQLite only.
"""
from __future__ import annotations

import functools
import sqlite3

import pandas as pd
import pytest

import rating.symbol_rating_store as rating_store_mod
from pipeline.production_steps import _record_symbol_ratings
from rating.symbol_rating_store import SymbolRatingStore
from settings import settings


def _bad(symbol: str, is_held):
    return {"symbol": symbol, "score": 20.0, "action_signal": "RISK REDUCE",
            "tier": "BAD", "is_held": is_held}


@pytest.fixture
def db_url(tmp_path):
    return f"sqlite:///{tmp_path / 'symbol_rating_unknown_holding.db'}"


class TestRecordSymbolRatingsUnknownHolding:
    def test_nan_shares_records_an_unknown_holding_not_a_measured_false(
        self, db_url, monkeypatch,
    ):
        monkeypatch.setattr(settings, "SYMBOL_RATING_ENABLED", True)
        monkeypatch.setattr(
            rating_store_mod, "SymbolRatingStore",
            functools.partial(SymbolRatingStore, db_url=db_url),
        )
        df = pd.DataFrame([
            {"Symbol": "UNK", "Score": 20.0, "Action Signal": "RISK REDUCE",
             "Robinhood Shares": float("nan")},
            {"Symbol": "FLAT", "Score": 20.0, "Action Signal": "RISK REDUCE",
             "Robinhood Shares": 0.0},
            {"Symbol": "HELD", "Score": 20.0, "Action Signal": "RISK REDUCE",
             "Robinhood Shares": 10.0},
        ])
        assert _record_symbol_ratings(df, "cycle-1") == 3

        by_symbol = {r["symbol"]: r for r in SymbolRatingStore(db_url=db_url).get_recent()}
        assert by_symbol["UNK"]["is_held"] is None  # the bug: False
        assert by_symbol["FLAT"]["is_held"] is False
        assert by_symbol["HELD"]["is_held"] is True


class TestAutoDropFailsOpenOnUnknownHolding:
    def test_unknown_newest_row_is_not_excluded(self, db_url):
        store = SymbolRatingStore(db_url=db_url)
        for _ in range(5):
            store.record_ratings([_bad("AAA", False), _bad("BBB", False)])
        # Newest cycle: AAA's snapshot unknown, BBB measured not held.
        store.record_ratings([_bad("AAA", None), _bad("BBB", False)])

        excluded = store.get_excluded_symbols(threshold_cycles=5)
        assert "AAA" not in excluded  # unknown holding -> keep tracking
        assert "BBB" in excluded       # measured not held -> still dropped

    def test_skipped_unknown_holdings_are_logged_once_per_call(self, db_url, caplog):
        import logging

        store = SymbolRatingStore(db_url=db_url)
        store.record_ratings([_bad("AAA", None), _bad("BBB", None), _bad("CCC", False)])
        with caplog.at_level(logging.INFO, logger=rating_store_mod.logger.name):
            store.get_excluded_symbols(threshold_cycles=1)
        msgs = [r.getMessage() for r in caplog.records if "auto-drop" in r.getMessage()]
        assert msgs == ["auto-drop: 2 symbol(s) skipped, holding unknown"]

    def test_no_log_when_every_holding_is_known(self, db_url, caplog):
        import logging

        store = SymbolRatingStore(db_url=db_url)
        store.record_ratings([_bad("CCC", False)])
        with caplog.at_level(logging.INFO, logger=rating_store_mod.logger.name):
            store.get_excluded_symbols(threshold_cycles=1)
        assert not [r for r in caplog.records if "auto-drop" in r.getMessage()]

    def test_unknown_cycle_still_counts_toward_the_bad_streak(self, db_url):
        """The tier is real data; only the holding is unknown. Once a later
        cycle measures "not held", the outage cycle's BAD still counts."""
        store = SymbolRatingStore(db_url=db_url)
        store.record_ratings([_bad("AAA", False)])
        store.record_ratings([_bad("AAA", None)])
        store.record_ratings([_bad("AAA", False)])
        assert store.get_consecutive_bad_cycles("AAA") == 3
        assert store.get_excluded_symbols(threshold_cycles=3) == {"AAA"}


class TestAdditiveMigrationFromTheOldSchema:
    """A table created before ``held_known`` existed (the operator's live DB)."""

    @staticmethod
    def _old_schema_db(tmp_path) -> str:
        path = tmp_path / "old_schema.db"
        conn = sqlite3.connect(path)
        conn.execute(
            "CREATE TABLE symbol_rating_events ("
            "id INTEGER PRIMARY KEY AUTOINCREMENT, timestamp DATETIME NOT NULL, "
            "cycle_id VARCHAR(64), symbol VARCHAR(20) NOT NULL, score FLOAT NOT NULL, "
            "action_signal VARCHAR(20), tier VARCHAR(10) NOT NULL, is_held BOOLEAN NOT NULL)"
        )
        for _ in range(5):
            conn.execute(
                "INSERT INTO symbol_rating_events (timestamp, cycle_id, symbol, score, "
                "action_signal, tier, is_held) VALUES ('2026-11-01 00:00:00', 'c', 'OLD', "
                "20.0, 'RISK REDUCE', 'BAD', 0)"
            )
        conn.commit()
        conn.close()
        return f"sqlite:///{path}"

    def test_readonly_store_before_migration_keeps_working(self, tmp_path):
        url = self._old_schema_db(tmp_path)
        ro = SymbolRatingStore(db_url=url, readonly=True)
        assert ro.get_consecutive_bad_cycles("OLD") == 5
        assert ro.get_excluded_symbols(threshold_cycles=5) == {"OLD"}
        assert ro.get_recent(symbol="OLD")[0]["is_held"] is False

    def test_write_mode_store_adds_the_column_and_old_rows_read_as_measured(self, tmp_path):
        url = self._old_schema_db(tmp_path)
        store = SymbolRatingStore(db_url=url)  # runs the migration
        SymbolRatingStore(db_url=url)          # idempotent: second open is a no-op

        cols = {r[1] for r in sqlite3.connect(tmp_path / "old_schema.db").execute(
            "PRAGMA table_info(symbol_rating_events)")}
        assert "held_known" in cols

        # Legacy rows (held_known NULL) keep their old meaning.
        assert store.get_excluded_symbols(threshold_cycles=5) == {"OLD"}
        # A new unknown-holding row on top stops the drop.
        store.record_ratings([_bad("OLD", None)])
        assert store.get_excluded_symbols(threshold_cycles=5) == set()
        assert store.get_recent(symbol="OLD")[0]["is_held"] is None
