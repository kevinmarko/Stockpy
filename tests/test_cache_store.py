"""
tests/test_cache_store.py
=========================
Tests for cache/cache_store.py.

Coverage
--------
- CacheEntry: age_seconds, is_fresh
- Cache.get / set / invalidate / clear (key-value)
- TTL expiry and force-refresh
- Custom expires_at override
- Serialisation round-trips: dict, DataFrame, Series
- Database survives process restart (re-open same SQLite file)
- @cached decorator: second call is a cache hit; force=True bypasses cache;
  different args → different keys; expired entry triggers refresh
- get_history_incremental: cold cache (full fetch), warm cache (no fetch),
  expired cache (delta fetch with logged "Fetching history delta from" message),
  delta merges and de-duplicates correctly, empty delta handled gracefully
- CADENCE_REGISTRY: all required keys present; CADENCE_TTL covers every Cadence
- Thread safety: concurrent readers don't corrupt state
"""

from __future__ import annotations

import io
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

import cache.cache_store as cs
from cache.cache_store import (
    CADENCE_REGISTRY,
    CADENCE_TTL,
    Cache,
    CacheEntry,
    Cadence,
    _blob_to_df,
    _df_to_blob,
    _from_json,
    _make_key,
    _to_json,
    cached,
    get_default_cache,
)


# ─────────────────────────────────────────────────────────────────────────────
# FIXTURES
# ─────────────────────────────────────────────────────────────────────────────

@pytest.fixture()
def tmp_cache(tmp_path: Path) -> Cache:
    """Isolated Cache backed by a temp SQLite file."""
    c = Cache(tmp_path / "test.db")
    yield c
    c.close()


@pytest.fixture(autouse=True)
def isolate_singleton(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Redirect the module-level singleton to a per-test temp file.

    This prevents decorator tests from bleeding into each other or touching
    the production cache/cache.db.
    """
    test_cache = Cache(tmp_path / "singleton.db")
    monkeypatch.setattr(cs, "_default_cache", test_cache)
    yield
    test_cache.close()
    # Reset so the next test starts fresh.
    monkeypatch.setattr(cs, "_default_cache", None)


# ─────────────────────────────────────────────────────────────────────────────
# CacheEntry
# ─────────────────────────────────────────────────────────────────────────────

class TestCacheEntry:
    def test_age_seconds_approximately_correct(self) -> None:
        now = datetime.now(timezone.utc)
        entry = CacheEntry(
            value=42,
            fetched_at=now - timedelta(seconds=30),
            expires_at=now + timedelta(hours=1),
            cadence=Cadence.DAILY,
        )
        assert 29 <= entry.age_seconds <= 33  # allow 3 s clock slop

    def test_is_fresh_before_expiry(self) -> None:
        now = datetime.now(timezone.utc)
        fresh = CacheEntry(
            value="data",
            fetched_at=now - timedelta(seconds=1),
            expires_at=now + timedelta(hours=1),
            cadence=Cadence.DAILY,
        )
        assert fresh.is_fresh is True

    def test_is_stale_after_expiry(self) -> None:
        now = datetime.now(timezone.utc)
        stale = CacheEntry(
            value="data",
            fetched_at=now - timedelta(hours=2),
            expires_at=now - timedelta(hours=1),
            cadence=Cadence.DAILY,
        )
        assert stale.is_fresh is False


# ─────────────────────────────────────────────────────────────────────────────
# Cache key-value API
# ─────────────────────────────────────────────────────────────────────────────

class TestCacheKeyValue:
    def test_set_and_get_returns_same_value(self, tmp_cache: Cache) -> None:
        tmp_cache.set("ns", "key1", {"x": 1, "y": 2.5}, Cadence.DAILY)
        entry = tmp_cache.get("ns", "key1")
        assert entry is not None
        assert entry.value == {"x": 1, "y": 2.5}
        assert entry.cadence == Cadence.DAILY
        assert entry.is_fresh

    def test_get_missing_key_returns_none(self, tmp_cache: Cache) -> None:
        assert tmp_cache.get("ns", "nonexistent") is None

    def test_expired_entry_returns_none(self, tmp_cache: Cache) -> None:
        # Write with an explicit past expires_at to simulate immediate expiry.
        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        tmp_cache.set("ns", "old", "value", Cadence.DAILY, expires_at=past)
        assert tmp_cache.get("ns", "old") is None

    def test_explicit_expires_at_overrides_cadence_ttl(self, tmp_cache: Cache) -> None:
        far_future = datetime.now(timezone.utc) + timedelta(days=1000)
        tmp_cache.set("ns", "key_ff", "hello", Cadence.INTRADAY, expires_at=far_future)
        entry = tmp_cache.get("ns", "key_ff")
        assert entry is not None
        # INTRADAY TTL is 5 minutes, but far_future means it's still fresh.
        assert entry.is_fresh
        assert abs((entry.expires_at - far_future).total_seconds()) < 1

    def test_invalidate_removes_entry(self, tmp_cache: Cache) -> None:
        tmp_cache.set("ns", "k", "v", Cadence.DAILY)
        assert tmp_cache.get("ns", "k") is not None
        tmp_cache.invalidate("ns", "k")
        assert tmp_cache.get("ns", "k") is None

    def test_invalidate_nonexistent_is_silent(self, tmp_cache: Cache) -> None:
        tmp_cache.invalidate("ns", "ghost")  # must not raise

    def test_clear_namespace_removes_only_that_namespace(self, tmp_cache: Cache) -> None:
        tmp_cache.set("a", "k1", 1, Cadence.DAILY)
        tmp_cache.set("b", "k2", 2, Cadence.DAILY)
        tmp_cache.clear("a")
        assert tmp_cache.get("a", "k1") is None
        assert tmp_cache.get("b", "k2") is not None

    def test_clear_all_removes_everything(self, tmp_cache: Cache) -> None:
        tmp_cache.set("x", "k", 1, Cadence.DAILY)
        tmp_cache.set("y", "k", 2, Cadence.DAILY)
        tmp_cache.clear()
        assert tmp_cache.get("x", "k") is None
        assert tmp_cache.get("y", "k") is None

    def test_set_overwrites_existing_value(self, tmp_cache: Cache) -> None:
        tmp_cache.set("ns", "k", "first", Cadence.DAILY)
        tmp_cache.set("ns", "k", "second", Cadence.DAILY)
        entry = tmp_cache.get("ns", "k")
        assert entry is not None
        assert entry.value == "second"

    def test_survives_process_restart(self, tmp_path: Path) -> None:
        """Data persists in the SQLite file across Cache instances."""
        db_path = tmp_path / "persist.db"
        c1 = Cache(db_path)
        c1.set("persist_ns", "ticker", {"price": 42.0}, Cadence.QUARTERLY)
        c1.close()

        c2 = Cache(db_path)
        entry = c2.get("persist_ns", "ticker")
        c2.close()

        assert entry is not None
        assert entry.value == {"price": 42.0}

    def test_fetched_at_is_utc_aware(self, tmp_cache: Cache) -> None:
        tmp_cache.set("ns", "k", 1, Cadence.DAILY)
        entry = tmp_cache.get("ns", "k")
        assert entry is not None
        assert entry.fetched_at.tzinfo is not None

    def test_expires_at_honours_cadence_ttl(self, tmp_cache: Cache) -> None:
        before = datetime.now(timezone.utc)
        tmp_cache.set("ns", "k", 1, Cadence.QUARTERLY)
        entry = tmp_cache.get("ns", "k")
        after = datetime.now(timezone.utc)
        assert entry is not None
        expected_min = before + CADENCE_TTL[Cadence.QUARTERLY]
        expected_max = after + CADENCE_TTL[Cadence.QUARTERLY]
        assert expected_min <= entry.expires_at <= expected_max


# ─────────────────────────────────────────────────────────────────────────────
# Serialisation round-trips
# ─────────────────────────────────────────────────────────────────────────────

class TestSerialisation:
    def test_dict_round_trip(self, tmp_cache: Cache) -> None:
        original = {"symbol": "AAPL", "pe": 25.3, "sector": "Technology"}
        tmp_cache.set("ns", "k", original, Cadence.DAILY)
        entry = tmp_cache.get("ns", "k")
        assert entry is not None
        assert entry.value == original

    def test_list_round_trip(self, tmp_cache: Cache) -> None:
        original = [1, 2.5, "three", None]
        tmp_cache.set("ns", "k", original, Cadence.DAILY)
        entry = tmp_cache.get("ns", "k")
        assert entry is not None
        assert entry.value == original

    def test_scalar_int_round_trip(self, tmp_cache: Cache) -> None:
        tmp_cache.set("ns", "k", 99, Cadence.DAILY)
        entry = tmp_cache.get("ns", "k")
        assert entry is not None
        assert entry.value == 99

    def test_dataframe_round_trip_via_json(self) -> None:
        dates = pd.date_range("2024-01-01", periods=3, freq="B")
        df = pd.DataFrame({"Close": [100.0, 101.0, 99.5], "Volume": [1000, 1200, 800]}, index=dates)
        blob = _df_to_blob(df)
        recovered = _blob_to_df(blob)
        assert len(recovered) == 3
        assert list(recovered.columns) == list(df.columns)
        pd.testing.assert_series_equal(
            recovered["Close"].reset_index(drop=True),
            df["Close"].reset_index(drop=True),
            check_names=False,
        )

    def test_dataframe_tz_aware_index_normalised_to_naive(self) -> None:
        dates = pd.date_range("2024-01-01", periods=5, freq="B", tz="UTC")
        df = pd.DataFrame({"Close": range(5)}, index=dates)
        blob = _df_to_blob(df)
        recovered = _blob_to_df(blob)
        assert recovered.index.tz is None  # tz-naive after round-trip

    def test_series_in_json_round_trip(self) -> None:
        s = pd.Series({"a": 1.0, "b": 2.0})
        raw = _to_json(s)
        restored = _from_json(raw)
        assert isinstance(restored, pd.Series)
        assert float(restored["a"]) == 1.0

    def test_make_key_short_is_verbatim(self) -> None:
        k = _make_key("AAPL")
        assert k == "'AAPL'"

    def test_make_key_long_is_hashed(self) -> None:
        long_args = ["x" * 200]
        k = _make_key(*long_args)
        assert len(k) == 64  # SHA-256 hex length

    def test_make_key_deterministic(self) -> None:
        assert _make_key("AAPL", 42) == _make_key("AAPL", 42)

    def test_make_key_differs_on_different_args(self) -> None:
        assert _make_key("AAPL") != _make_key("MSFT")


# ─────────────────────────────────────────────────────────────────────────────
# @cached decorator
# ─────────────────────────────────────────────────────────────────────────────

class TestCachedDecorator:
    def test_second_call_is_cache_hit_network_called_once(self) -> None:
        call_count = {"n": 0}

        @cached("fundamentals", Cadence.QUARTERLY)
        def fetch_fund(symbol: str) -> dict:
            call_count["n"] += 1
            return {"pe_ratio": 25.0, "symbol": symbol}

        r1 = fetch_fund("AAPL")
        r2 = fetch_fund("AAPL")

        assert call_count["n"] == 1, "network should be called only once"
        assert r1 == r2
        assert r1["symbol"] == "AAPL"

    def test_second_call_logs_cache_hit(self, caplog: pytest.LogCaptureFixture) -> None:
        @cached("fundamentals", Cadence.QUARTERLY)
        def fetch_fund2(symbol: str) -> dict:
            return {"pe": 10.0}

        fetch_fund2("AAPL")
        with caplog.at_level("INFO", logger="cache.cache_store"):
            fetch_fund2("AAPL")
        assert any("Cache hit" in r.message for r in caplog.records), (
            "second call should log a cache hit"
        )

    def test_force_true_bypasses_cache(self) -> None:
        call_count = {"n": 0}

        @cached("fundamentals", Cadence.QUARTERLY)
        def fetch_fund3(symbol: str) -> dict:
            call_count["n"] += 1
            return {"n": call_count["n"]}

        r1 = fetch_fund3("AAPL")
        r2 = fetch_fund3("AAPL", force=True)

        assert call_count["n"] == 2, "force=True must trigger a fresh fetch"
        assert r1["n"] == 1
        assert r2["n"] == 2

    def test_different_args_produce_different_cache_entries(self) -> None:
        call_count = {"n": 0}

        @cached("fundamentals", Cadence.QUARTERLY)
        def fetch_fund4(symbol: str) -> dict:
            call_count["n"] += 1
            return {"symbol": symbol}

        fetch_fund4("AAPL")
        fetch_fund4("MSFT")

        assert call_count["n"] == 2, "different args must be cached separately"

    def test_expired_entry_triggers_network_call(self) -> None:
        call_count = {"n": 0}

        @cached("fundamentals", Cadence.QUARTERLY)
        def fetch_fund5(symbol: str) -> dict:
            call_count["n"] += 1
            return {"n": call_count["n"]}

        fetch_fund5("AAPL")  # populate cache
        assert call_count["n"] == 1

        # Expire the entry by writing a past expires_at directly.
        store = get_default_cache()
        key = _make_key("AAPL")
        past = datetime.now(timezone.utc) - timedelta(seconds=1)
        store.set("fundamentals", key, {"n": 0}, Cadence.QUARTERLY, expires_at=past)

        fetch_fund5("AAPL")  # must re-fetch
        assert call_count["n"] == 2

    def test_decorator_exposes_metadata_attributes(self) -> None:
        @cached("company_profile", Cadence.YEARLY)
        def fetch_profile(symbol: str) -> dict:
            return {}

        assert fetch_profile._cache_namespace == "company_profile"
        assert fetch_profile._cache_cadence == Cadence.YEARLY


# ─────────────────────────────────────────────────────────────────────────────
# get_history_incremental
# ─────────────────────────────────────────────────────────────────────────────

class TestHistoryIncremental:
    """Uses DAILY cadence (20-hour TTL) but manipulates last_fetched_at directly
    in SQLite to simulate expiry without sleeping."""

    def _make_initial_df(self) -> pd.DataFrame:
        dates = pd.bdate_range("2024-01-01", "2024-01-05")  # 5 bars Mon-Fri
        return pd.DataFrame({"Close": [100.0, 101.0, 102.0, 103.0, 104.0]}, index=dates)

    def _make_delta_df(self) -> pd.DataFrame:
        dates = pd.bdate_range("2024-01-08", "2024-01-10")  # 3 bars next week
        return pd.DataFrame({"Close": [105.0, 106.0, 107.0]}, index=dates)

    def test_cold_cache_full_fetch_called(self, tmp_cache: Cache) -> None:
        initial = self._make_initial_df()
        call_log: list[dict] = []

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            call_log.append({"symbol": symbol, "start": start})
            return initial

        result = tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="test_hist"
        )
        assert len(call_log) == 1
        assert call_log[0]["start"] is None
        assert len(result) == 5

    def test_warm_cache_within_ttl_no_network_call(self, tmp_cache: Cache) -> None:
        initial = self._make_initial_df()
        call_log: list[dict] = []

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            call_log.append({"symbol": symbol, "start": start})
            return initial

        # Populate cache.
        tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="test_warm"
        )
        assert len(call_log) == 1

        # Second call within TTL: must return cached data without a network call.
        result = tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="test_warm"
        )
        assert len(call_log) == 1, "no second network call within TTL"
        assert len(result) == 5

    def test_expired_cache_triggers_delta_fetch_with_log(
        self, tmp_cache: Cache, caplog: pytest.LogCaptureFixture
    ) -> None:
        initial = self._make_initial_df()
        delta = self._make_delta_df()
        call_log: list[dict] = []

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            call_log.append({"symbol": symbol, "start": start})
            return initial if start is None else delta

        # Populate.
        tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="test_delta"
        )
        assert len(call_log) == 1

        # Simulate TTL expiry by pushing last_fetched_at 25 hours into the past.
        expired_ts = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        tmp_cache._conn.execute(
            "UPDATE history_cache SET last_fetched_at=? WHERE symbol=? AND namespace=?",
            (expired_ts, "AAPL", "test_delta"),
        )

        with caplog.at_level("INFO", logger="cache.cache_store"):
            result = tmp_cache.get_history_incremental(
                "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="test_delta"
            )

        # Delta fetch should have been triggered.
        assert len(call_log) == 2
        # f0334 + w214: the start arg reaches HISTORY_OVERLAP_BARS bars behind
        # the last cached bar, so a partial in-progress last bar (2024-01-05)
        # is refreshed and the settled bars before it can be compared. With
        # only 5 cached bars the window starts at the first one.
        assert call_log[1]["start"] == "2024-01-01"
        # Log should contain the "delta from" message.
        delta_logs = [r.message for r in caplog.records if "delta from" in r.message.lower()]
        assert delta_logs, "expected 'Fetching history delta from' log message"

    def test_partial_last_bar_is_replaced_by_the_refetched_bar(self, tmp_cache: Cache) -> None:
        """f0334: the last cached bar (partial, session in progress) must be
        re-fetched and replace the stale value."""
        initial = self._make_initial_df()  # last bar 2024-01-05 close 104.0
        corrected = pd.DataFrame(
            {"Close": [109.5, 110.0]},
            index=pd.to_datetime(["2024-01-05", "2024-01-08"]),
        )

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            return initial if start is None else corrected

        tmp_cache.get_history_incremental("AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_partial")
        expired_ts = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        tmp_cache._conn.execute(
            "UPDATE history_cache SET last_fetched_at=? WHERE symbol=? AND namespace=?",
            (expired_ts, "AAPL", "t_partial"),
        )
        result = tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_partial"
        )
        assert result.loc["2024-01-05", "Close"] == 109.5
        assert len(result) == 6

    # ── w214: adjustment-basis change on the overlap ─────────────────────── #

    @staticmethod
    def _expire(tmp_cache: Cache, namespace: str) -> None:
        expired_ts = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        tmp_cache._conn.execute(
            "UPDATE history_cache SET last_fetched_at=? WHERE symbol=? AND namespace=?",
            (expired_ts, "AAPL", namespace),
        )

    def test_delta_window_starts_overlap_bars_before_the_last_bar(self, tmp_cache: Cache) -> None:
        dates = pd.bdate_range("2024-01-01", periods=10)  # last bar 2024-01-12
        initial = pd.DataFrame({"Close": np.arange(100.0, 110.0)}, index=dates)
        starts: list = []

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            starts.append(start)
            return initial if start is None else initial.loc[start:]

        tmp_cache.get_history_incremental("AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_win")
        self._expire(tmp_cache, "t_win")
        tmp_cache.get_history_incremental("AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_win")
        # HISTORY_OVERLAP_BARS (5) settled bars + the last bar itself.
        assert cs.HISTORY_OVERLAP_BARS == 5
        assert starts[1] == dates[-6].strftime("%Y-%m-%d")

    def test_adjustment_basis_change_triggers_a_full_refetch(self, tmp_cache: Cache) -> None:
        """A 2:1 split after the cache was written: the vendor's adjusted
        series halves every earlier close. Stitching the new delta onto the
        old cache would show a fake -50% return at the seam; the cache must
        be discarded and the full (consistent) history taken instead."""
        dates = pd.bdate_range("2024-01-01", periods=8)
        old_basis = pd.DataFrame({"Close": [200.0, 202.0, 204.0, 206.0, 208.0]}, index=dates[:5])
        new_basis = pd.DataFrame(
            {"Close": [100.0, 101.0, 102.0, 103.0, 104.0, 105.0, 106.0, 107.0]}, index=dates
        )
        calls: list = []

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            calls.append(start)
            if not calls[1:]:
                return old_basis  # cold fetch
            return new_basis if start is None else new_basis.loc[start:]

        tmp_cache.get_history_incremental("AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_split")
        self._expire(tmp_cache, "t_split")
        result = tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_split"
        )
        assert calls[-1] is None, "a full re-fetch must follow the basis change"
        pd.testing.assert_series_equal(result["Close"], new_basis["Close"], check_freq=False)
        rets = result["Close"].pct_change().dropna()
        assert rets.abs().max() < 0.05, "no fake split return at a seam"
        # The persisted copy is the consistent full series too.
        self._expire(tmp_cache, "t_split")
        again = tmp_cache.get_history_incremental(
            "AAPL", lambda s, start=None: new_basis.loc[start:] if start else new_basis,
            cadence=Cadence.DAILY, namespace="t_split",
        )
        pd.testing.assert_series_equal(again["Close"], new_basis["Close"], check_freq=False)

    def test_basis_change_with_a_failed_full_refetch_is_not_persisted(self, tmp_cache: Cache) -> None:
        dates = pd.bdate_range("2024-01-01", periods=6)
        old_basis = pd.DataFrame({"Close": [200.0, 202.0, 204.0, 206.0, 208.0]}, index=dates[:5])
        restated = pd.DataFrame({"Close": [100.0, 101.0, 102.0, 103.0, 104.0, 105.0]}, index=dates)
        n = {"calls": 0}

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            n["calls"] += 1
            if n["calls"] == 1:
                return old_basis
            return restated.loc[start:] if start else pd.DataFrame()

        tmp_cache.get_history_incremental("AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_fail")
        self._expire(tmp_cache, "t_fail")
        before = tmp_cache._conn.execute(
            "SELECT last_fetched_at, data FROM history_cache WHERE symbol='AAPL' AND namespace='t_fail'"
        ).fetchone()
        result = tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_fail"
        )
        after = tmp_cache._conn.execute(
            "SELECT last_fetched_at, data FROM history_cache WHERE symbol='AAPL' AND namespace='t_fail'"
        ).fetchone()
        # Never a stitched series: the old (internally consistent) cache is
        # served and the row is untouched, so the next call retries.
        assert list(result["Close"]) == [200.0, 202.0, 204.0, 206.0, 208.0]
        assert before == after

    def test_clean_overlap_appends_without_a_full_refetch(self, tmp_cache: Cache) -> None:
        dates = pd.bdate_range("2024-01-01", periods=8)
        full = pd.DataFrame({"Close": np.arange(100.0, 108.0)}, index=dates)
        calls: list = []

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            calls.append(start)
            if len(calls) == 1:
                return full.iloc[:5]
            return full.loc[start:]

        tmp_cache.get_history_incremental("AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_clean")
        self._expire(tmp_cache, "t_clean")
        result = tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_clean"
        )
        assert len(calls) == 2 and calls[1] is not None  # no full re-fetch
        pd.testing.assert_series_equal(result["Close"], full["Close"], check_freq=False)

    def test_forming_last_bar_difference_alone_is_not_a_basis_change(self, tmp_cache: Cache) -> None:
        """Only the settled bars are compared: a last bar that was cached
        mid-session legitimately differs from its final value."""
        dates = pd.bdate_range("2024-01-01", periods=6)
        cached = pd.DataFrame({"Close": [100.0, 101.0, 102.0, 103.0, 103.7]}, index=dates[:5])
        fresh = pd.DataFrame({"Close": [100.0, 101.0, 102.0, 103.0, 104.0, 105.0]}, index=dates)
        calls: list = []

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            calls.append(start)
            return cached if len(calls) == 1 else fresh.loc[start:]

        tmp_cache.get_history_incremental("AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_form")
        self._expire(tmp_cache, "t_form")
        result = tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_form"
        )
        assert len(calls) == 2  # merged, not re-fetched in full
        assert result.loc["2024-01-05", "Close"] == 104.0
        assert len(result) == 6

    # ── Empty cold fetch: short-lived marker, never persisted history ──────
    # f0335 (PR #1563): an empty frame must never be pinned in history_cache for
    # the cadence window. br013 (batch review 13): but a genuinely empty full
    # history (a delisted symbol) must not re-download on every call either, so
    # a marker in cache_entries answers for min(cadence TTL, EMPTY_RESULT_TTL).

    _EMPTY_NS = "t_empty"
    _MARKER_NS = "t_empty__empty_history"

    def _history_row_count(self, cache: Cache, namespace: str) -> int:
        return cache._conn.execute(
            "SELECT COUNT(*) FROM history_cache WHERE namespace=?", (namespace,)
        ).fetchone()[0]

    def _marker_row(self, cache: Cache, symbol: str):
        return cache._conn.execute(
            "SELECT fetched_at, expires_at FROM cache_entries WHERE namespace=? AND key=?",
            (self._MARKER_NS, symbol),
        ).fetchone()

    def test_empty_cold_history_fetch_is_not_persisted(self, tmp_cache: Cache) -> None:
        """f0335: the empty frame never reaches history_cache; br013: within the
        marker's TTL the second call is served without a fetch."""
        calls = {"n": 0}

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            calls["n"] += 1
            return pd.DataFrame()

        first = tmp_cache.get_history_incremental("DLST", fetch_fn, cadence=Cadence.DAILY, namespace=self._EMPTY_NS)
        assert first.empty
        assert self._history_row_count(tmp_cache, self._EMPTY_NS) == 0  # f0335 kept
        second = tmp_cache.get_history_incremental("DLST", fetch_fn, cadence=Cadence.DAILY, namespace=self._EMPTY_NS)
        assert second.empty
        assert calls["n"] == 1  # marker hit, no second full download
        assert self._history_row_count(tmp_cache, self._EMPTY_NS) == 0

    def test_empty_history_marker_ttl_is_capped(self, tmp_cache: Cache) -> None:
        """The marker lives min(CADENCE_TTL[cadence], EMPTY_RESULT_TTL): never the
        cadence's full 20h/7d/90d window (the f0335 failure mode), and never
        longer than a short cadence's own TTL."""
        from cache.cache_store import EMPTY_RESULT_TTL

        for cadence in (Cadence.INTRADAY, Cadence.DAILY, Cadence.QUARTERLY):
            sym = f"E_{cadence.name}"
            tmp_cache.get_history_incremental(
                sym, lambda s, start=None: pd.DataFrame(), cadence=cadence, namespace=self._EMPTY_NS
            )
            row = self._marker_row(tmp_cache, sym)
            assert row is not None
            ttl = datetime.fromisoformat(row[1]) - datetime.fromisoformat(row[0])
            expected = min(CADENCE_TTL[cadence], EMPTY_RESULT_TTL)
            assert abs((ttl - expected).total_seconds()) < 1, cadence
        assert CADENCE_TTL[Cadence.INTRADAY] < EMPTY_RESULT_TTL < CADENCE_TTL[Cadence.DAILY]

    def test_empty_history_marker_expiry_refetches(self, tmp_cache: Cache) -> None:
        """Once the marker expires the full history is fetched again, and real
        data then persists normally."""
        calls = {"n": 0}
        good = self._make_initial_df()

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            calls["n"] += 1
            return pd.DataFrame() if calls["n"] == 1 else good

        first = tmp_cache.get_history_incremental("RELIST", fetch_fn, cadence=Cadence.DAILY, namespace=self._EMPTY_NS)
        assert first.empty
        # Within the TTL the marker answers.
        assert tmp_cache.get_history_incremental("RELIST", fetch_fn, cadence=Cadence.DAILY, namespace=self._EMPTY_NS).empty
        assert calls["n"] == 1
        # Expire the marker without sleeping.
        past = (datetime.now(timezone.utc) - timedelta(seconds=1)).isoformat()
        tmp_cache._conn.execute(
            "UPDATE cache_entries SET expires_at=? WHERE namespace=? AND key=?",
            (past, self._MARKER_NS, "RELIST"),
        )
        tmp_cache._conn.commit()
        second = tmp_cache.get_history_incremental("RELIST", fetch_fn, cadence=Cadence.DAILY, namespace=self._EMPTY_NS)
        assert calls["n"] == 2
        assert len(second) == 5
        assert self._history_row_count(tmp_cache, self._EMPTY_NS) == 1
        # Warm path now: no further fetch.
        third = tmp_cache.get_history_incremental("RELIST", fetch_fn, cadence=Cadence.DAILY, namespace=self._EMPTY_NS)
        assert calls["n"] == 2
        assert len(third) == 5

    def test_none_cold_history_fetch_is_not_marked(self, tmp_cache: Cache) -> None:
        """None is the failed-fetch signal: no marker, no history row, and the
        next call retries the fetch."""
        calls = {"n": 0}
        good = self._make_initial_df()

        def fetch_fn(symbol: str, start: Optional[str] = None) -> Optional[pd.DataFrame]:
            calls["n"] += 1
            return None if calls["n"] == 1 else good

        first = tmp_cache.get_history_incremental("FAIL", fetch_fn, cadence=Cadence.DAILY, namespace=self._EMPTY_NS)
        assert isinstance(first, pd.DataFrame) and first.empty
        assert self._marker_row(tmp_cache, "FAIL") is None
        assert self._history_row_count(tmp_cache, self._EMPTY_NS) == 0
        second = tmp_cache.get_history_incremental("FAIL", fetch_fn, cadence=Cadence.DAILY, namespace=self._EMPTY_NS)
        assert calls["n"] == 2
        assert len(second) == 5

    def test_empty_history_marker_is_per_namespace_and_cleared(self, tmp_cache: Cache) -> None:
        """The marker is scoped to (namespace, symbol) and clear(namespace)
        drops it with the namespace's history."""
        calls = {"n": 0}

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            calls["n"] += 1
            return pd.DataFrame()

        tmp_cache.get_history_incremental("DLST", fetch_fn, cadence=Cadence.DAILY, namespace=self._EMPTY_NS)
        tmp_cache.get_history_incremental("DLST", fetch_fn, cadence=Cadence.DAILY, namespace="other_ns")
        assert calls["n"] == 2  # a marker in one namespace does not answer another
        tmp_cache.get_history_incremental("DLST", fetch_fn, cadence=Cadence.DAILY, namespace=self._EMPTY_NS)
        tmp_cache.get_history_incremental("DLST", fetch_fn, cadence=Cadence.DAILY, namespace="other_ns")
        assert calls["n"] == 2  # each namespace's own marker answers its repeat call
        tmp_cache.clear(self._EMPTY_NS)
        assert self._marker_row(tmp_cache, "DLST") is None
        tmp_cache.get_history_incremental("DLST", fetch_fn, cadence=Cadence.DAILY, namespace=self._EMPTY_NS)
        assert calls["n"] == 3

    def test_delta_merged_and_deduped(self, tmp_cache: Cache) -> None:
        initial = self._make_initial_df()
        delta = self._make_delta_df()
        call_log: list[dict] = []

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            call_log.append(start)
            return initial if start is None else delta

        tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="test_merge"
        )
        # Expire the cache.
        expired_ts = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        tmp_cache._conn.execute(
            "UPDATE history_cache SET last_fetched_at=? WHERE symbol=? AND namespace=?",
            (expired_ts, "AAPL", "test_merge"),
        )

        result = tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="test_merge"
        )
        # 5 initial bars + 3 delta bars = 8 unique bars.
        assert len(result) == 8
        assert list(result.index) == sorted(result.index)

    def test_empty_delta_returns_cached_data(self, tmp_cache: Cache) -> None:
        initial = self._make_initial_df()
        call_count = {"n": 0}

        def fetch_fn(symbol: str, start: Optional[str] = None) -> pd.DataFrame:
            call_count["n"] += 1
            return initial if start is None else pd.DataFrame()

        tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="test_empty_delta"
        )
        expired_ts = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        tmp_cache._conn.execute(
            "UPDATE history_cache SET last_fetched_at=? WHERE symbol=? AND namespace=?",
            (expired_ts, "AAPL", "test_empty_delta"),
        )

        result = tmp_cache.get_history_incremental(
            "AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="test_empty_delta"
        )
        assert len(result) == 5  # same 5 bars, no new data
        assert call_count["n"] == 2

    def test_failed_delta_is_not_cached_as_fresh(self, tmp_cache: Cache) -> None:
        """sw255: a delta fetch returning None (failed) must serve the cached
        series WITHOUT advancing last_fetched_at, so the next call retries
        instead of treating the failure as fresh for the cadence window."""
        initial = self._make_initial_df()
        delta = self._make_delta_df()
        state = {"fail": True, "calls": 0}

        def fetch_fn(symbol: str, start: Optional[str] = None) -> Optional[pd.DataFrame]:
            state["calls"] += 1
            if start is None:
                return initial
            return None if state["fail"] else delta

        tmp_cache.get_history_incremental("AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_fail_delta")
        expired_ts = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        tmp_cache._conn.execute(
            "UPDATE history_cache SET last_fetched_at=? WHERE symbol=? AND namespace=?",
            (expired_ts, "AAPL", "t_fail_delta"),
        )
        result = tmp_cache.get_history_incremental("AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_fail_delta")
        assert len(result) == 5
        stored = tmp_cache._conn.execute(
            "SELECT last_fetched_at FROM history_cache WHERE symbol=? AND namespace=?",
            ("AAPL", "t_fail_delta"),
        ).fetchone()[0]
        assert stored == expired_ts, "a failed delta must not advance last_fetched_at"

        # The next call retries immediately (no TTL hit) and picks up the delta.
        state["fail"] = False
        calls_before = state["calls"]
        result = tmp_cache.get_history_incremental("AAPL", fetch_fn, cadence=Cadence.DAILY, namespace="t_fail_delta")
        assert state["calls"] == calls_before + 1
        assert len(result) == 8

    def test_fetch_fn_without_start_kwarg_falls_back_gracefully(
        self, tmp_cache: Cache
    ) -> None:
        """If fetch_fn doesn't accept start, TypeError is caught and full fetch happens."""
        initial = self._make_initial_df()
        call_count = {"n": 0}

        def fetch_fn_no_start(symbol: str) -> pd.DataFrame:  # no start kwarg
            call_count["n"] += 1
            return initial

        tmp_cache.get_history_incremental(
            "AAPL", fetch_fn_no_start, cadence=Cadence.DAILY, namespace="test_no_start"
        )
        expired_ts = (datetime.now(timezone.utc) - timedelta(hours=25)).isoformat()
        tmp_cache._conn.execute(
            "UPDATE history_cache SET last_fetched_at=? WHERE symbol=? AND namespace=?",
            (expired_ts, "AAPL", "test_no_start"),
        )

        result = tmp_cache.get_history_incremental(
            "AAPL", fetch_fn_no_start, cadence=Cadence.DAILY, namespace="test_no_start"
        )
        assert call_count["n"] == 2  # second call happened (fallback full fetch)
        assert len(result) == 5

    def test_history_survives_restart(self, tmp_path: Path) -> None:
        """Incremental history persists across Cache instances."""
        db = tmp_path / "hist.db"
        initial = self._make_initial_df()

        c1 = Cache(db)
        c1.get_history_incremental(
            "AAPL", lambda sym, start=None: initial, cadence=Cadence.DAILY, namespace="ns"
        )
        c1.close()

        call_count = {"n": 0}

        def fetch2(sym: str, start: Optional[str] = None) -> pd.DataFrame:
            call_count["n"] += 1
            return pd.DataFrame()

        c2 = Cache(db)
        result = c2.get_history_incremental("AAPL", fetch2, cadence=Cadence.DAILY, namespace="ns")
        c2.close()

        assert call_count["n"] == 0, "within TTL on second open: no network call"
        assert len(result) == 5

    def test_clear_history_namespace_removes_history(self, tmp_cache: Cache) -> None:
        initial = self._make_initial_df()
        tmp_cache.get_history_incremental(
            "AAPL", lambda s, start=None: initial, cadence=Cadence.DAILY, namespace="hist_ns"
        )
        tmp_cache.clear("hist_ns")

        call_count = {"n": 0}

        def fresh_fetch(sym: str, start: Optional[str] = None) -> pd.DataFrame:
            call_count["n"] += 1
            return initial

        tmp_cache.get_history_incremental(
            "AAPL", fresh_fetch, cadence=Cadence.DAILY, namespace="hist_ns"
        )
        assert call_count["n"] == 1, "after clear, cache is cold again"


# ─────────────────────────────────────────────────────────────────────────────
# Cadence registry & TTL completeness
# ─────────────────────────────────────────────────────────────────────────────

class TestCadenceRegistry:
    def test_cadence_ttl_covers_all_cadences(self) -> None:
        for cadence in Cadence:
            assert cadence in CADENCE_TTL, f"CADENCE_TTL missing {cadence}"
            assert CADENCE_TTL[cadence].total_seconds() > 0

    def test_cadence_registry_has_required_keys(self) -> None:
        required = {
            "quotes",
            "daily_bars",
            "fundamentals",
            "financials",
            "dividends_meta",
            "analyst_ratings",
            "earnings_calendar",
            "company_profile",
            "macro_regime_inputs",
        }
        missing = required - set(CADENCE_REGISTRY)
        assert not missing, f"CADENCE_REGISTRY missing keys: {missing}"

    def test_registry_values_are_cadence_instances(self) -> None:
        for k, v in CADENCE_REGISTRY.items():
            assert isinstance(v, Cadence), f"CADENCE_REGISTRY[{k!r}] is not a Cadence"

    def test_ttl_ordering_makes_sense(self) -> None:
        """Coarser cadences must have longer TTLs."""
        assert CADENCE_TTL[Cadence.INTRADAY] < CADENCE_TTL[Cadence.DAILY]
        assert CADENCE_TTL[Cadence.DAILY] < CADENCE_TTL[Cadence.WEEKLY]
        assert CADENCE_TTL[Cadence.WEEKLY] < CADENCE_TTL[Cadence.MONTHLY]
        assert CADENCE_TTL[Cadence.MONTHLY] < CADENCE_TTL[Cadence.QUARTERLY]
        assert CADENCE_TTL[Cadence.QUARTERLY] < CADENCE_TTL[Cadence.YEARLY]


# ─────────────────────────────────────────────────────────────────────────────
# Thread safety (light smoke test)
# ─────────────────────────────────────────────────────────────────────────────

class TestThreadSafety:
    def test_concurrent_reads_do_not_corrupt(self, tmp_cache: Cache) -> None:
        """Many threads reading simultaneously must all get the same value."""
        tmp_cache.set("ns", "shared", {"ok": True}, Cadence.DAILY)

        results: list[Optional[CacheEntry]] = []
        lock = threading.Lock()

        def reader() -> None:
            entry = tmp_cache.get("ns", "shared")
            with lock:
                results.append(entry)

        threads = [threading.Thread(target=reader) for _ in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert all(e is not None and e.value == {"ok": True} for e in results), (
            "all 20 concurrent reads should return the correct value"
        )

    def test_concurrent_writes_do_not_corrupt(self, tmp_cache: Cache) -> None:
        """Many threads writing different keys must all succeed without error."""
        errors: list[Exception] = []

        def writer(i: int) -> None:
            try:
                tmp_cache.set("ns", f"key_{i}", i, Cadence.DAILY)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=writer, args=(i,)) for i in range(20)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        assert not errors, f"concurrent writes raised: {errors}"
        for i in range(20):
            entry = tmp_cache.get("ns", f"key_{i}")
            assert entry is not None and entry.value == i


class TestCachedDecoratorSkipsEmptyResults:
    """f0335: @cached stored None/empty results for the full TTL."""

    def test_none_and_empty_are_not_cached(self, tmp_cache: Cache) -> None:
        from cache.cache_store import _inject_cache, cached

        _inject_cache(tmp_cache)
        try:
            calls = {"n": 0}

            @cached("t_dec_empty", Cadence.QUARTERLY)
            def fetch(sym: str):
                calls["n"] += 1
                return None if calls["n"] == 1 else {"v": 1}

            assert fetch("AAPL") is None
            assert fetch("AAPL") == {"v": 1}   # refetched, the None was not cached
            assert fetch("AAPL") == {"v": 1}
            assert calls["n"] == 2             # the real value IS cached
        finally:
            _inject_cache(None)

    def test_empty_frame_and_dict_not_cached(self, tmp_cache: Cache) -> None:
        from cache.cache_store import _is_empty_result

        assert _is_empty_result(None) and _is_empty_result({}) and _is_empty_result([])
        assert _is_empty_result(pd.DataFrame())
        assert not _is_empty_result(pd.DataFrame({"a": [1]}))
        assert not _is_empty_result(0) and not _is_empty_result({"a": 1})


class TestCachedDecoratorNegativeCachesEmptyAnswers:
    """Batch review 13 (br013): a genuinely empty answer (a non-dividend payer,
    no analyst ratings) is cached for a short negative TTL, not refetched on
    every call; None (the failed-fetch signal) is still never stored, and an
    empty answer is never held for the cadence's full TTL (f0335)."""

    @pytest.mark.parametrize("empty", [{}, [], pd.DataFrame()])
    def test_empty_answer_is_served_from_cache_within_the_negative_ttl(self, tmp_cache: Cache, empty) -> None:
        from cache.cache_store import _inject_cache, cached

        _inject_cache(tmp_cache)
        try:
            calls = {"n": 0}

            @cached("t_dec_neg", Cadence.QUARTERLY)
            def fetch(sym: str):
                calls["n"] += 1
                return empty

            fetch("KO")
            fetch("KO")
            assert calls["n"] == 1  # the second call is a cache hit, not a vendor call
        finally:
            _inject_cache(None)

    def test_empty_answer_ttl_is_short_not_the_cadence_ttl(self, tmp_cache: Cache) -> None:
        from datetime import datetime, timezone

        from cache.cache_store import CADENCE_TTL, EMPTY_RESULT_TTL, _inject_cache, cached

        _inject_cache(tmp_cache)
        try:
            @cached("t_dec_neg_ttl", Cadence.YEARLY)
            def fetch(sym: str):
                return {}

            before = datetime.now(timezone.utc)
            fetch("KO")
            row = tmp_cache._conn.execute(
                "SELECT expires_at FROM cache_entries WHERE namespace = ?", ("t_dec_neg_ttl",)
            ).fetchone()
            expires = datetime.fromisoformat(row[0])
            assert expires - before <= EMPTY_RESULT_TTL + timedelta(seconds=5)
            assert EMPTY_RESULT_TTL < CADENCE_TTL[Cadence.YEARLY]
        finally:
            _inject_cache(None)

    def test_expired_empty_answer_refetches(self, tmp_cache: Cache) -> None:
        from cache.cache_store import _inject_cache, cached

        _inject_cache(tmp_cache)
        try:
            calls = {"n": 0}

            @cached("t_dec_neg_exp", Cadence.QUARTERLY)
            def fetch(sym: str):
                calls["n"] += 1
                return {} if calls["n"] == 1 else {"v": 1}

            assert fetch("KO") == {}
            tmp_cache._conn.execute(
                "UPDATE cache_entries SET expires_at = ? WHERE namespace = ?",
                ("2000-01-01T00:00:00+00:00", "t_dec_neg_exp"),
            )
            assert fetch("KO") == {"v": 1}
            assert calls["n"] == 2
        finally:
            _inject_cache(None)
