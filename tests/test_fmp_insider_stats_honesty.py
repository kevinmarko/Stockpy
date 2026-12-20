"""FMP insider-statistics honesty fixes (PR ``fmp-insider-stats-honesty``).

One test class per defect from the 2026-12-01 insider study design review
(section 5, "Code traps"); each test fails on the code before the fix:

1. an undefined acquired/disposed ratio is NaN/NULL, never the vendor's 0.0 and
   never a share-based ratio (a different unit)  -> ``data/fmp_feeds_market.py``
2. open-market ``Insider_Purchases_Q`` / ``Insider_Sales_Q`` columns
3. ``HistoricalStore.get_insider_stats`` returns real rows only, with an
   optional lag filter (a future-dated row is never returned)
4. the store read-back is outside the fetch budget
5. a lag/cadence setting of 0 is honored, not turned into the default
6. ``cik`` is stored (and added in place to an existing DB)
7. append-only ``insider_stats_versions``
8. the one-time junk cleanup (``prune_insider_junk`` / its CLI)

Offline: FMP responses are mocked, every store is a temp-file ``HistoricalStore``.
"""
from __future__ import annotations

import datetime as _datetime_module
import itertools
import json
import sqlite3
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import config
from data.fmp_feeds_market import fetch_insider_stats
from data.historical_store import HistoricalStore
from pipeline.production_steps import (
    _FMP_INSIDER_COLUMNS,
    _apply_fmp_insider,
    _int_setting,
)
from settings import settings


def _resp(payload) -> MagicMock:
    resp = MagicMock()
    resp.status_code = 200
    resp.headers = {}
    resp.json.return_value = payload
    return resp


class _FrozenDate(_datetime_module.date):
    """``date.today()`` is 2026-04-10 (Q1 2026 ended 10 days earlier)."""

    @classmethod
    def today(cls):
        return cls(2026, 4, 10)


@pytest.fixture
def fmp_on(monkeypatch):
    monkeypatch.setattr(settings, "FMP_API_KEY", "test-key-abc123")
    monkeypatch.setattr(settings, "FMP_MAX_RETRIES", 0)
    monkeypatch.setattr(settings, "FMP_INSIDER_ENABLED", True)
    monkeypatch.setattr(settings, "FMP_INSIDER_REFRESH_DAYS", 7)
    monkeypatch.setattr(settings, "FMP_INSIDER_MIN_LAG_DAYS", 45)
    return settings


@pytest.fixture
def store(tmp_path):
    return HistoricalStore(db_path=str(tmp_path / "insider_honesty.db"))


@pytest.fixture
def real_store(store, monkeypatch):
    """Substituted for the ``HistoricalStore()`` the feed constructs itself."""
    monkeypatch.setattr("data.historical_store.HistoricalStore", lambda *a, **k: store)
    return store


def _db(store) -> str:
    return store._db_path


def _q(store, sql, *params):
    with closing(sqlite3.connect(_db(store))) as conn, conn:
        return conn.execute(sql, params).fetchall()


def _row(symbol="AAPL", year=2025, quarter=4, **kw):
    base = {
        "symbol": symbol, "year": year, "quarter": quarter,
        "acquired_transactions": 4, "disposed_transactions": 8,
        "acquired_disposed_ratio": 0.5, "total_acquired": 400.0,
        "total_disposed": 800.0, "total_purchases": 2, "total_sales": 6,
        "source": "fmp",
    }
    base.update(kw)
    return base


def _raw(store, symbol="AAPL", year=2025, quarter=4, source="fmp",
         fetched_at="2026-11-01T00:00:00+00:00", **kw):
    """Insert a row straight into SQL, bypassing ``upsert_insider_stats``'s
    junk filter (how junk got into the live DB before the upsert refused it)."""
    row = _row(symbol, year, quarter, source=source, **kw)
    cols = [c for c in row if c != "symbol"]
    with closing(sqlite3.connect(_db(store))) as conn, conn:
        conn.execute(
            f"INSERT OR REPLACE INTO insider_stats (symbol, fetched_at, {', '.join(cols)}) "
            f"VALUES (?, ?, {', '.join('?' * len(cols))})",
            (symbol, fetched_at, *[row[c] for c in cols]),
        )


# ─────────────────────────────────────────────────────────────────────────────
# 1. undefined ratio is NaN, never 0.0 and never a share ratio
# ─────────────────────────────────────────────────────────────────────────────

class TestUndefinedRatioIsNotZero:
    def test_vendor_zero_with_no_dispositions_is_nan(self, fmp_on):
        payload = [{
            "symbol": "AAPL", "year": 2026, "quarter": 1,
            "acquiredTransactions": 7, "disposedTransactions": 0,
            "acquiredDisposedRatio": 0.0,
            "totalAcquired": 5000.0, "totalDisposed": 0.0,
        }]
        with patch("data.fmp_client.requests.get", return_value=_resp(payload)):
            rows = fetch_insider_stats("AAPL")
        ratio = rows[0]["acquired_disposed_ratio"]
        assert ratio != ratio  # NaN: the most bullish quarter must not read as 0.0

    def test_vendor_ratio_with_dispositions_is_kept(self, fmp_on):
        payload = [{
            "symbol": "AAPL", "year": 2026, "quarter": 1,
            "acquiredTransactions": 5, "disposedTransactions": 12,
            "acquiredDisposedRatio": 0.4167,
        }]
        with patch("data.fmp_client.requests.get", return_value=_resp(payload)):
            rows = fetch_insider_stats("AAPL")
        assert rows[0]["acquired_disposed_ratio"] == pytest.approx(0.4167)

    def test_a_real_zero_ratio_survives(self, fmp_on):
        """No acquisitions but some dispositions is a genuine 0.0."""
        payload = [{
            "symbol": "AAPL", "year": 2026, "quarter": 1,
            "acquiredTransactions": 0, "disposedTransactions": 3,
            "acquiredDisposedRatio": 0.0,
        }]
        with patch("data.fmp_client.requests.get", return_value=_resp(payload)):
            rows = fetch_insider_stats("AAPL")
        assert rows[0]["acquired_disposed_ratio"] == 0.0

    def test_share_totals_never_stand_in_for_the_transaction_ratio(self, fmp_on):
        payload = [{
            "symbol": "AAPL", "year": 2026, "quarter": 1,
            "totalAcquired": 3000.0, "totalDisposed": 12000.0,
        }]
        with patch("data.fmp_client.requests.get", return_value=_resp(payload)):
            rows = fetch_insider_stats("AAPL")
        ratio = rows[0]["acquired_disposed_ratio"]
        assert ratio != ratio

    def test_store_writes_null_for_a_zero_ratio_without_dispositions(self, store):
        store.upsert_insider_stats([_row(disposed_transactions=0, acquired_disposed_ratio=0.0)])
        assert _q(store, "SELECT acquired_disposed_ratio FROM insider_stats") == [(None,)]

    def test_rows_stored_before_the_fix_read_back_as_none(self, store):
        store.upsert_insider_stats([_row()])
        with closing(sqlite3.connect(_db(store))) as conn, conn:  # the legacy vendor 0.0
            conn.execute(
                "UPDATE insider_stats SET disposed_transactions = 0, "
                "acquired_disposed_ratio = 0.0"
            )
        assert store.get_insider_stats("AAPL")[0]["acquired_disposed_ratio"] is None

    def test_dashboard_ratio_is_nan_for_an_undefined_quarter(self, fmp_on, real_store):
        real_store.upsert_insider_stats([_row(year=2020, quarter=1)])
        with closing(sqlite3.connect(_db(real_store))) as conn, conn:
            conn.execute(
                "UPDATE insider_stats SET disposed_transactions = 0, "
                "acquired_disposed_ratio = 0.0"
            )
        df = pd.DataFrame({"Symbol": ["AAPL"]})
        _apply_fmp_insider(df)
        assert pd.isna(df["Insider_Buy_Sell_Ratio"].iloc[0])
        assert df["Insider_Purchases_Q"].iloc[0] == 2  # the counts are still measured


# ─────────────────────────────────────────────────────────────────────────────
# 2. the open-market purchase / sale count columns
# ─────────────────────────────────────────────────────────────────────────────

class TestPurchaseAndSaleColumns:
    def test_columns_are_declared_and_in_the_dashboard_schema(self):
        assert {"Insider_Purchases_Q", "Insider_Sales_Q"} <= set(_FMP_INSIDER_COLUMNS)
        keys = {c["key"] for c in config.COLUMN_SCHEMA}
        assert {"Insider_Buy_Sell_Ratio", "Insider_Purchases_Q", "Insider_Sales_Q"} <= keys

    def test_counts_come_from_the_latest_quarter_usable_under_the_lag(
        self, fmp_on, real_store, monkeypatch,
    ):
        monkeypatch.setattr(_datetime_module, "date", _FrozenDate)
        real_store.upsert_insider_stats([
            _row(year=2026, quarter=1, total_purchases=99, total_sales=99),  # 10d old
            _row(year=2025, quarter=4, total_purchases=3, total_sales=17),   # 100d old
            _row(year=2025, quarter=3, total_purchases=1, total_sales=1),
        ])
        df = pd.DataFrame({"Symbol": ["AAPL"]})
        _apply_fmp_insider(df)
        assert df["Insider_Purchases_Q"].iloc[0] == 3
        assert df["Insider_Sales_Q"].iloc[0] == 17

    def test_an_unreported_count_is_nan_not_zero(self, fmp_on, real_store):
        real_store.upsert_insider_stats([
            _row(year=2020, quarter=1, total_purchases=None, total_sales=None),
        ])
        df = pd.DataFrame({"Symbol": ["AAPL"]})
        _apply_fmp_insider(df)
        assert pd.isna(df["Insider_Purchases_Q"].iloc[0])
        assert pd.isna(df["Insider_Sales_Q"].iloc[0])

    def test_gate_off_nan_fills_all_three_columns(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_INSIDER_ENABLED", False)
        df = pd.DataFrame({"Symbol": ["AAPL"]})
        _apply_fmp_insider(df)
        for col in ("Insider_Buy_Sell_Ratio", "Insider_Purchases_Q", "Insider_Sales_Q"):
            assert df[col].isna().all()


# ─────────────────────────────────────────────────────────────────────────────
# 3. get_insider_stats returns real rows only
# ─────────────────────────────────────────────────────────────────────────────

class TestGetInsiderStatsRealRowsOnly:
    def _seed_junk(self, store):
        _raw(store, year=0, quarter=1)        # year-0 vendor junk
        _raw(store, year=24, quarter=2)       # year-24 vendor junk
        _raw(store, year=2031, quarter=4)     # future-dated by a mistyped date
        _raw(store, year=2025, quarter=0)     # invalid quarter
        _raw(store, year=2025, quarter=5)     # invalid quarter
        _raw(store, year=2026, quarter=4, source="other")  # not an FMP row
        store.mark_insider_fetched("AAPL")  # the year-0 'fmp-no-data' sentinel

    def test_junk_sentinels_and_future_rows_are_excluded(self, store):
        self._seed_junk(store)
        store.upsert_insider_stats([_row(year=2025, quarter=4)])
        rows = store.get_insider_stats("AAPL", as_of=date(2026, 4, 10))
        assert [(r["year"], r["quarter"]) for r in rows] == [(2025, 4)]

    def test_limit_one_is_the_newest_real_quarter_not_a_junk_row(self, store):
        self._seed_junk(store)
        store.upsert_insider_stats([_row(year=2025, quarter=4), _row(year=2025, quarter=3)])
        rows = store.get_insider_stats("AAPL", limit=1, as_of=date(2026, 4, 10))
        assert [(r["year"], r["quarter"]) for r in rows] == [(2025, 4)]

    def test_perturbation_a_future_dated_row_is_never_returned(self, store):
        """Mutate the future: adding rows dated after today must leave the
        read bit-identical."""
        store.upsert_insider_stats([_row(year=2025, quarter=4), _row(year=2025, quarter=3)])
        as_of = date(2026, 4, 10)
        before = store.get_insider_stats("AAPL", as_of=as_of)
        before_limit = store.get_insider_stats("AAPL", limit=1, as_of=as_of)
        for year, quarter in [(2026, 2), (2026, 4), (2027, 1), (2031, 4), (9999, 4)]:
            _raw(store, year=year, quarter=quarter, total_purchases=777)
            assert store.get_insider_stats("AAPL", as_of=as_of) == before
            assert store.get_insider_stats("AAPL", limit=1, as_of=as_of) == before_limit
        assert all(r["total_purchases"] != 777 for r in before)

    def test_a_quarter_ending_today_is_real_one_ending_tomorrow_is_not(self, store):
        store.upsert_insider_stats([_row(year=2026, quarter=1)])
        assert store.get_insider_stats("AAPL", as_of=date(2026, 3, 31))
        assert not store.get_insider_stats("AAPL", as_of=date(2026, 3, 30))

    def test_the_lag_filter_is_optional_and_applied_before_limit(self, store):
        store.upsert_insider_stats([_row(year=2026, quarter=1), _row(year=2025, quarter=4)])
        as_of = date(2026, 4, 10)  # Q1 ended 10 days ago
        assert store.get_insider_stats("AAPL", limit=1, as_of=as_of)[0]["quarter"] == 1
        lagged = store.get_insider_stats("AAPL", limit=1, as_of=as_of, min_lag_days=45)
        assert [(r["year"], r["quarter"]) for r in lagged] == [(2025, 4)]
        assert store.get_insider_stats("AAPL", as_of=as_of, min_lag_days=0)[0]["quarter"] == 1

    def test_real_only_false_is_the_raw_archive_read(self, store):
        self._seed_junk(store)
        raw = store.get_insider_stats("AAPL", real_only=False)
        assert len(raw) == 7  # six junk rows + the sentinel, nothing hidden
        assert any(r["source"] == "fmp-no-data" for r in raw)

    def test_the_pipeline_does_not_read_a_junk_row_for_the_dashboard(
        self, fmp_on, real_store,
    ):
        real_store.upsert_insider_stats([
            _row(year=2025, quarter=4, total_purchases=3),
            _row(year=2031, quarter=4, total_purchases=555),
        ])
        df = pd.DataFrame({"Symbol": ["AAPL"]})
        _apply_fmp_insider(df)
        assert df["Insider_Purchases_Q"].iloc[0] == 3


# ─────────────────────────────────────────────────────────────────────────────
# 4. the read-back is outside the fetch budget
# ─────────────────────────────────────────────────────────────────────────────

class TestStoredValueSurvivesTheFetchBudget:
    def test_symbols_beyond_the_budget_still_get_their_stored_value(
        self, fmp_on, real_store, monkeypatch,
    ):
        monkeypatch.setattr(settings, "FMP_MAX_SECONDS_PER_CYCLE", 10.0)
        for sym, purchases in (("AAA", 1), ("BBB", 2), ("CCC", 3)):
            real_store.upsert_insider_stats([
                _row(symbol=sym, year=2020, quarter=1, total_purchases=purchases),
            ])
        df = pd.DataFrame({"Symbol": ["AAA", "BBB", "CCC"]})
        # The deadline call, then AAA in budget, then BBB/CCC over budget.
        ticks = itertools.chain([1000.0, 1000.0, 1020.0], itertools.repeat(1020.0))
        with patch("time.monotonic", side_effect=ticks), patch(
            "data.fmp_feeds_market.fetch_insider_stats", return_value=None,
        ) as mock_fetch:
            _apply_fmp_insider(df)
        assert {c.args[0] for c in mock_fetch.call_args_list} <= {"AAA"}  # budgeted fetch
        assert list(df["Insider_Purchases_Q"]) == [1, 2, 3]  # every symbol is filled

    def test_a_beyond_budget_symbol_with_nothing_stored_is_still_nan(
        self, fmp_on, real_store, monkeypatch,
    ):
        monkeypatch.setattr(settings, "FMP_MAX_SECONDS_PER_CYCLE", 10.0)
        df = pd.DataFrame({"Symbol": ["AAA", "BBB"]})
        ticks = itertools.chain([1000.0, 1020.0], itertools.repeat(1020.0))
        with patch("time.monotonic", side_effect=ticks), patch(
            "data.fmp_feeds_market.fetch_insider_stats",
        ) as mock_fetch:
            _apply_fmp_insider(df)
        mock_fetch.assert_not_called()
        assert df["Insider_Purchases_Q"].isna().all()


# ─────────────────────────────────────────────────────────────────────────────
# 5. a setting of 0 is not replaced by the default
# ─────────────────────────────────────────────────────────────────────────────

class TestZeroSettingIsHonored:
    def test_int_setting_only_falls_back_on_none_or_invalid(self, monkeypatch):
        monkeypatch.setattr(settings, "FMP_INSIDER_MIN_LAG_DAYS", 0)
        assert _int_setting("FMP_INSIDER_MIN_LAG_DAYS", 45) == 0
        monkeypatch.setattr(settings, "FMP_INSIDER_MIN_LAG_DAYS", None)
        assert _int_setting("FMP_INSIDER_MIN_LAG_DAYS", 45) == 45
        monkeypatch.setattr(settings, "FMP_INSIDER_MIN_LAG_DAYS", "junk")
        assert _int_setting("FMP_INSIDER_MIN_LAG_DAYS", 45) == 45
        monkeypatch.setattr(settings, "FMP_INSIDER_MIN_LAG_DAYS", 30)
        assert _int_setting("FMP_INSIDER_MIN_LAG_DAYS", 45) == 30
        assert _int_setting("NO_SUCH_SETTING_XYZ", 7) == 7

    def test_lag_zero_reads_a_quarter_that_ended_ten_days_ago(
        self, fmp_on, real_store, monkeypatch,
    ):
        monkeypatch.setattr(_datetime_module, "date", _FrozenDate)
        real_store.upsert_insider_stats([
            _row(year=2026, quarter=1, total_purchases=9),   # ended 10 days ago
            _row(year=2025, quarter=4, total_purchases=3),
        ])
        monkeypatch.setattr(settings, "FMP_INSIDER_MIN_LAG_DAYS", 0)
        df = pd.DataFrame({"Symbol": ["AAPL"]})
        _apply_fmp_insider(df)
        assert df["Insider_Purchases_Q"].iloc[0] == 9  # 0 stays 0, not 45

        monkeypatch.setattr(settings, "FMP_INSIDER_MIN_LAG_DAYS", 45)
        df = pd.DataFrame({"Symbol": ["AAPL"]})
        _apply_fmp_insider(df)
        assert df["Insider_Purchases_Q"].iloc[0] == 3

    def test_refresh_days_zero_is_floored_to_one_day_not_every_cycle(
        self, fmp_on, real_store, monkeypatch,
    ):
        """0 would refetch ~555 symbols every cycle; it is floored to 1 day.
        (None/invalid still give the 7-day default.)"""
        monkeypatch.setattr(settings, "FMP_INSIDER_REFRESH_DAYS", 0)
        real_store.upsert_insider_stats([_row(year=2020, quarter=1)])  # fetched just now
        df = pd.DataFrame({"Symbol": ["AAPL"]})
        with patch("data.fmp_feeds_market.fetch_insider_stats", return_value=None) as fetch:
            _apply_fmp_insider(df)
        fetch.assert_not_called()  # fresh: not due

        two_days = (datetime.now(timezone.utc) - timedelta(days=2)).isoformat()
        with closing(sqlite3.connect(_db(real_store))) as conn, conn:
            conn.execute("UPDATE insider_stats SET fetched_at = ?", (two_days,))
        with patch("data.fmp_feeds_market.fetch_insider_stats", return_value=None) as fetch:
            _apply_fmp_insider(pd.DataFrame({"Symbol": ["AAPL"]}))
        fetch.assert_called_once_with("AAPL", strict=True)  # >= 1 day: due


# ─────────────────────────────────────────────────────────────────────────────
# 6. cik is stored
# ─────────────────────────────────────────────────────────────────────────────

class TestCikIsStored:
    def test_parser_keeps_the_cik_as_a_string(self, fmp_on):
        payload = [{
            "symbol": "AAPL", "cik": "0000320193", "year": 2026, "quarter": 1,
            "acquiredTransactions": 1, "disposedTransactions": 2,
        }]
        with patch("data.fmp_client.requests.get", return_value=_resp(payload)):
            rows = fetch_insider_stats("AAPL")
        assert rows[0]["cik"] == "0000320193"

    def test_a_missing_cik_is_none(self, fmp_on):
        payload = [{"symbol": "AAPL", "year": 2026, "quarter": 1}]
        with patch("data.fmp_client.requests.get", return_value=_resp(payload)):
            assert fetch_insider_stats("AAPL")[0]["cik"] is None

    def test_cik_round_trips_through_the_store(self, store):
        store.upsert_insider_stats([_row(cik="0000320193")])
        assert store.get_insider_stats("AAPL")[0]["cik"] == "0000320193"

    def test_a_refetch_without_a_cik_keeps_the_stored_one(self, store):
        store.upsert_insider_stats([_row(cik="0000320193")])
        store.upsert_insider_stats([_row()])
        assert store.get_insider_stats("AAPL")[0]["cik"] == "0000320193"

    def test_an_existing_db_gets_the_column_added_in_place(self, tmp_path):
        db = str(tmp_path / "legacy.db")
        with closing(sqlite3.connect(db)) as conn, conn:  # the pre-cik schema, with a stored row
            conn.execute(
                """CREATE TABLE insider_stats (
                    symbol TEXT NOT NULL, year INTEGER NOT NULL, quarter INTEGER NOT NULL,
                    acquired_transactions INTEGER, disposed_transactions INTEGER,
                    acquired_disposed_ratio REAL, total_acquired REAL, total_disposed REAL,
                    total_purchases INTEGER, total_sales INTEGER, source TEXT,
                    fetched_at TEXT NOT NULL, PRIMARY KEY (symbol, year, quarter))"""
            )
            conn.execute(
                "INSERT INTO insider_stats (symbol, year, quarter, total_purchases, "
                "source, fetched_at) VALUES ('AAPL', 2025, 4, 3, 'fmp', '2026-08-12T00:00:00+00:00')"
            )
        legacy = HistoricalStore(db_path=db)
        cols = {r[1] for r in _q(legacy, "PRAGMA table_info(insider_stats)")}
        assert "cik" in cols
        row = legacy.get_insider_stats("AAPL")[0]
        assert row["total_purchases"] == 3 and row["cik"] is None
        HistoricalStore(db_path=db)  # idempotent: a second connect must not re-ALTER
        assert legacy.upsert_insider_stats([_row(cik="0000320193")]) == 1


# ─────────────────────────────────────────────────────────────────────────────
# 7. append-only version history
# ─────────────────────────────────────────────────────────────────────────────

_VERSIONS_SQL = (
    "SELECT symbol, year, quarter, change_kind, total_purchases, observed_at "
    "FROM insider_stats_versions ORDER BY id"
)


class TestVersionHistory:
    def test_a_new_row_gets_a_version_row_with_a_utc_observed_at(self, store):
        before = datetime.now(timezone.utc)
        store.upsert_insider_stats([_row()])
        rows = _q(store, _VERSIONS_SQL)
        assert [(r[0], r[1], r[2], r[3]) for r in rows] == [("AAPL", 2025, 4, "new")]
        observed = datetime.fromisoformat(rows[0][5])
        assert observed.tzinfo is not None and observed >= before - timedelta(seconds=1)

    def test_an_identical_refetch_adds_no_version_row(self, store):
        store.upsert_insider_stats([_row()])
        store.upsert_insider_stats([_row()])
        assert len(_q(store, _VERSIONS_SQL)) == 1

    def test_a_restatement_appends_and_the_old_version_is_kept(self, store):
        store.upsert_insider_stats([_row(total_purchases=2)])
        store.upsert_insider_stats([_row(total_purchases=5)])
        rows = _q(store, _VERSIONS_SQL)
        assert [(r[3], r[4]) for r in rows] == [("new", 2), ("restated", 5)]
        assert store.get_insider_stats("AAPL")[0]["total_purchases"] == 5  # live row = latest

    def test_a_stored_row_that_predates_the_table_is_baselined_on_first_restatement(
        self, store,
    ):
        store.upsert_insider_stats([_row(total_purchases=2)])
        with closing(sqlite3.connect(_db(store))) as conn, conn:  # as if stored before this PR
            conn.execute("DELETE FROM insider_stats_versions")
            conn.execute("UPDATE insider_stats SET fetched_at = '2026-08-12T00:00:00+00:00'")
        store.upsert_insider_stats([_row(total_purchases=6)])
        rows = _q(store, _VERSIONS_SQL)
        assert [(r[3], r[4]) for r in rows] == [("baseline", 2), ("restated", 6)]
        assert rows[0][5] == "2026-08-12T00:00:00+00:00"  # observed when it was fetched

    def test_an_unchanged_legacy_row_is_not_a_restatement(self, store):
        """Pre-fix rows carry the vendor 0.0 ratio and no cik; refreshing them
        with the same figures (ratio now NULL, cik now known) is not a change."""
        store.upsert_insider_stats([_row(disposed_transactions=0, acquired_disposed_ratio=None)])
        with closing(sqlite3.connect(_db(store))) as conn, conn:
            conn.execute("DELETE FROM insider_stats_versions")
            conn.execute("UPDATE insider_stats SET acquired_disposed_ratio = 0.0")
        store.upsert_insider_stats([
            _row(disposed_transactions=0, acquired_disposed_ratio=float("nan"), cik="0000320193"),
        ])
        assert _q(store, _VERSIONS_SQL) == []
        assert store.get_insider_stats("AAPL")[0]["cik"] == "0000320193"

    def test_a_real_row_next_to_a_sentinel_is_new_not_restated(self, store):
        store.mark_insider_fetched("AAPL")
        store.upsert_insider_stats([_row()])
        assert [r[3] for r in _q(store, _VERSIONS_SQL)] == ["new"]

    def test_a_legacy_share_based_ratio_is_not_a_restatement(self, store):
        """Old rows may hold total_acquired/total_disposed as the ratio; the
        ratio is derived from the counts and is not compared."""
        store.upsert_insider_stats([_row()])  # counts 4 / 8
        with closing(sqlite3.connect(_db(store))) as conn, conn:
            conn.execute("DELETE FROM insider_stats_versions")
            conn.execute("UPDATE insider_stats SET acquired_disposed_ratio = 0.123")
        store.upsert_insider_stats([_row()])  # same counts, ratio now 0.5
        assert _q(store, _VERSIONS_SQL) == []
        assert store.get_insider_stats("AAPL")[0]["acquired_disposed_ratio"] == pytest.approx(0.5)

    def test_a_changed_count_is_still_a_restatement(self, store):
        store.upsert_insider_stats([_row()])
        store.upsert_insider_stats([_row(acquired_transactions=5)])
        assert [r[3] for r in _q(store, _VERSIONS_SQL)] == ["new", "restated"]

    def test_the_table_is_not_part_of_column_schema(self):
        assert not any("version" in c["key"].lower() for c in config.COLUMN_SCHEMA)


# ─────────────────────────────────────────────────────────────────────────────
# 8. one-time junk cleanup
# ─────────────────────────────────────────────────────────────────────────────

class TestPruneInsiderJunk:
    AS_OF = date(2026, 12, 1)

    def _seed(self, store):
        store.upsert_insider_stats([
            _row("AAPL", 2025, 4),                    # real
            _row("MSFT", 2025, 4),                    # real
        ])
        _raw(store, "AAPL", 0, 2)                     # year-0 junk
        _raw(store, "AAPL", 24, 1)                    # year-24 junk
        _raw(store, "AAPL", 2029, 3)                  # future-dated junk
        _raw(store, "MSFT", 2031, 4)                  # future-dated junk
        store.mark_insider_fetched("NVDA")            # cadence sentinel, no data
        store.mark_insider_fetched("AAPL")            # sentinel next to real rows

    def _snapshot(self, store):
        return _q(
            store,
            "SELECT symbol, year, quarter, source, fetched_at, acquired_disposed_ratio "
            "FROM insider_stats ORDER BY symbol, year, quarter",
        )

    def test_dry_run_reports_and_changes_nothing(self, store):
        self._seed(store)
        before = self._snapshot(store)
        report = store.prune_insider_junk(dry_run=True, as_of=self.AS_OF)
        assert self._snapshot(store) == before
        assert report["dry_run"] is True
        assert report["junk_rows"] == 4
        assert report["by_reason"] == {
            "implausible_year": 2, "future_quarter": 2,
        }
        assert report["sentinels_kept"] == 2

    def test_apply_removes_junk_keeps_sentinels_and_real_rows(self, store):
        self._seed(store)
        report = store.prune_insider_junk(dry_run=False, as_of=self.AS_OF)
        assert report["junk_rows"] == 4
        remaining = {(r[0], r[1], r[2], r[3]) for r in self._snapshot(store)}
        assert remaining == {
            ("AAPL", 2025, 4, "fmp"), ("AAPL", 0, 0, "fmp-no-data"),
            ("MSFT", 2025, 4, "fmp"), ("NVDA", 0, 0, "fmp-no-data"),
        }

    def test_apply_is_idempotent(self, store):
        self._seed(store)
        store.prune_insider_junk(dry_run=False, as_of=self.AS_OF)
        after_first = self._snapshot(store)
        second = store.prune_insider_junk(dry_run=False, as_of=self.AS_OF)
        assert second["junk_rows"] == 0 and second["cadence_restamped"] == 0
        assert self._snapshot(store) == after_first

    def test_the_cadence_gate_still_sees_a_fresh_stamp_after_the_prune(self, store):
        """A symbol whose only recent row is junk keeps its 'fetched' stamp."""
        _raw(store, "ZZZ", 2031, 4)
        stamp = "2026-11-30T12:00:00+00:00"
        with closing(sqlite3.connect(_db(store))) as conn, conn:
            conn.execute("UPDATE insider_stats SET fetched_at = ?", (stamp,))
        assert store.latest_insider_fetched_at("ZZZ") == stamp
        report = store.prune_insider_junk(dry_run=False, as_of=self.AS_OF)
        assert report["cadence_restamped"] == 1
        assert store.latest_insider_fetched_at("ZZZ") == stamp
        assert store.get_insider_stats("ZZZ", real_only=False)[0]["source"] == "fmp-no-data"

    def test_sentinel_rows_still_drive_the_refresh_cadence(self, fmp_on, real_store):
        """mark_insider_fetched's year-0 sentinel is read by the cadence gate
        and must survive both the reader's filter and the prune."""
        real_store.mark_insider_fetched("NVDA")
        real_store.prune_insider_junk(dry_run=False, as_of=self.AS_OF)
        df = pd.DataFrame({"Symbol": ["NVDA"]})
        with patch("data.fmp_feeds_market.fetch_insider_stats") as fetch:
            _apply_fmp_insider(df)
        fetch.assert_not_called()  # fresh sentinel: not due
        assert df["Insider_Purchases_Q"].isna().all()

    def test_apply_nulls_the_vendor_zero_ratio_and_never_touches_versions(self, store):
        store.upsert_insider_stats([_row()])
        with closing(sqlite3.connect(_db(store))) as conn, conn:
            conn.execute(
                "UPDATE insider_stats SET disposed_transactions = 0, "
                "acquired_disposed_ratio = 0.0"
            )
        versions_before = _q(store, _VERSIONS_SQL)
        report = store.prune_insider_junk(dry_run=False, as_of=self.AS_OF)
        assert report["undefined_ratio_rows_nulled"] == 1
        assert _q(store, "SELECT acquired_disposed_ratio FROM insider_stats") == [(None,)]
        assert _q(store, _VERSIONS_SQL) == versions_before

    def test_cli_is_dry_run_by_default_and_apply_writes(self, store, capsys):
        from data.historical_store import _main

        self._seed(store)
        before = self._snapshot(store)
        assert _main(["prune-insider-junk", "--db-path", _db(store)]) == 0
        assert self._snapshot(store) == before
        report = json.loads(capsys.readouterr().out)
        assert report["dry_run"] is True and report["junk_rows"] >= 1

        assert _main(["prune-insider-junk", "--dry-run", "--db-path", _db(store)]) == 0
        capsys.readouterr()
        assert self._snapshot(store) == before

        assert _main(["prune-insider-junk", "--apply", "--db-path", _db(store)]) == 0
        assert json.loads(capsys.readouterr().out)["dry_run"] is False
        assert self._snapshot(store) != before


# ─────────────────────────────────────────────────────────────────────────────
# Review round: in-progress quarter, durable cleanup, cik migration failure
# ─────────────────────────────────────────────────────────────────────────────

class TestReviewRound:
    AS_OF = date(2026, 12, 1)

    def test_prune_keeps_the_in_progress_quarter_and_drops_a_not_yet_started_one(self, store):
        _raw(store, "AAPL", 2026, 4)   # started 2026-10-01: real, in progress
        _raw(store, "AAPL", 2027, 1)   # starts 2027-01-01: junk
        report = store.prune_insider_junk(dry_run=False, as_of=self.AS_OF)
        assert report["junk_rows"] == 1 and report["by_reason"] == {"future_quarter": 1}
        left = store.get_insider_stats("AAPL", real_only=False)
        assert [(r["year"], r["quarter"]) for r in left] == [(2026, 4)]

    def test_the_default_read_withholds_the_in_progress_quarter_until_it_ends(self, store):
        _raw(store, "AAPL", 2026, 4)
        _raw(store, "AAPL", 2026, 3)
        got = store.get_insider_stats("AAPL", as_of=self.AS_OF)
        assert [(r["year"], r["quarter"]) for r in got] == [(2026, 3)]
        assert store.get_insider_stats("AAPL", as_of=date(2026, 12, 31))[0]["quarter"] == 4

    def test_upsert_never_stores_junk_so_the_cleanup_is_durable(self, store):
        written = store.upsert_insider_stats([
            _row(year=0, quarter=1), _row(year=24, quarter=2), _row(year=2025, quarter=0),
            _row(year=2025, quarter=5), _row(year=2999, quarter=1), _row(year=2025, quarter=4),
        ])
        assert written == 1
        assert _q(store, "SELECT year, quarter FROM insider_stats") == [(2025, 4)]
        assert [r[3] for r in _q(store, _VERSIONS_SQL)] == ["new"]  # no junk versions

    def test_upsert_stores_the_in_progress_quarter(self, store):
        this_year = date.today().year
        assert store.upsert_insider_stats([_row(year=this_year, quarter=1)]) == 1

    def test_failed_cik_migration_is_not_memoised_and_is_retried(self, tmp_path, monkeypatch):
        import data.historical_store as hs

        db = str(tmp_path / "legacy_cik.db")
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                """CREATE TABLE insider_stats (
                    symbol TEXT NOT NULL, year INTEGER NOT NULL, quarter INTEGER NOT NULL,
                    acquired_transactions INTEGER, disposed_transactions INTEGER,
                    acquired_disposed_ratio REAL, total_acquired REAL, total_disposed REAL,
                    total_purchases INTEGER, total_sales INTEGER, source TEXT,
                    fetched_at TEXT NOT NULL, PRIMARY KEY (symbol, year, quarter))"""
            )
        key = __import__("os").path.abspath(db)
        monkeypatch.setattr(hs, "_INSIDER_STATS_ADD_CIK_DDL", "ALTER TABLE nope ADD COLUMN cik TEXT")
        HistoricalStore(db_path=db)
        assert key not in hs._ENSURED_DB_PATHS  # failure is not remembered
        assert "cik" not in {r[1] for r in sqlite3.connect(db).execute(
            "PRAGMA table_info(insider_stats)")}
        monkeypatch.setattr(hs, "_INSIDER_STATS_ADD_CIK_DDL", "ALTER TABLE insider_stats ADD COLUMN cik TEXT")
        retry = HistoricalStore(db_path=db)  # next construction retries and succeeds
        assert "cik" in {r[1] for r in sqlite3.connect(db).execute("PRAGMA table_info(insider_stats)")}
        assert retry.upsert_insider_stats([_row(cik="0000320193")]) == 1
        hs._ENSURED_DB_PATHS.discard(key)

    def test_cli_main_does_not_reconfigure_logging(self, store, capsys):
        import logging

        from data.historical_store import _main

        before = (logging.getLogger().level, list(logging.getLogger().handlers))
        _main(["prune-insider-junk", "--db-path", _db(store)])
        capsys.readouterr()
        assert (logging.getLogger().level, list(logging.getLogger().handlers)) == before
