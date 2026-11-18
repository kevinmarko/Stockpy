"""
tests/test_data_engine_fundamentals_fetch_fixes.py
===================================================
Data-pipeline review 2026-11-18, Agent 4 -- three fixes in
``DataEngine.fetch_fundamentals_raw`` / ``fetch_technical_raw_cached``:

A. An EMPTY ``info`` from ``CompositeProvider.get_fundamentals()`` (it never
   raises; ``{}`` means every source failed) is recorded as ``mark_no_data`` on
   the sink, never ``put`` -- but the entry is still returned in the batch dict.
B. The dividend history (the provider's ``get_dividends`` via the
   ``data_engine._raw_dividends`` seam -- FMP first; its yfinance fallback
   downloads the symbol's whole daily price history) is fetched once per
   symbol per TTL: the fundamentals TTL for
   a non-empty Series, the negative TTL for an empty one or a failed fetch.
C. ``fetch_technical_raw_cached``'s except-fallback returns the same window as
   the HistoricalStore path (tz-naive index, calendar-day cutoff); the flag-off
   path stays exactly ``fetch_technical_raw()``.

No network: ``data_engine._raw_dividends``, ``get_provider`` (or the bare
``YFinanceProvider`` fallback) and ``HistoricalStore`` are patched everywhere.
"""
import logging
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import data_engine
from data.partial_results import PartialResults
from data_engine import DataEngine, reset_dividends_cache


def _engine() -> DataEngine:
    return DataEngine(fred_api_key=None)


def _provider(info_by_symbol):
    provider = MagicMock()
    provider.get_fundamentals.side_effect = lambda s: info_by_symbol.get(s, {})
    return provider


def _dividend_series(n=3):
    idx = pd.to_datetime([f"{2020 + i}-06-15" for i in range(n)])
    return pd.Series([0.5 + i * 0.1 for i in range(n)], index=idx, dtype="float64")


class _TickerFactory:
    """Counts ``yf.Ticker`` constructions per symbol; serves canned dividends."""

    def __init__(self, dividends_by_symbol=None, raises_for=()):
        self.dividends_by_symbol = dividends_by_symbol or {}
        self.raises_for = set(raises_for)
        self.calls = []

    def __call__(self, symbol):
        self.calls.append(symbol)
        if symbol in self.raises_for:
            raise RuntimeError(f"yfinance down for {symbol}")
        m = MagicMock()
        m.dividends = self.dividends_by_symbol.get(symbol, pd.Series(dtype="float64"))
        return m

    def count(self, symbol):
        return self.calls.count(symbol)


def _dividends_seam(factory):
    """Serve ``factory``'s canned dividends through ``data_engine._raw_dividends``
    (the provider fetch seam the cache wraps: FMP first, never a direct
    ``yf.Ticker``), counting calls exactly as a ``yf.Ticker`` patch did."""
    def _fetch(symbol, provider=None):
        return factory(symbol).dividends
    return _fetch


def _bars_provider(histories):
    """A market-data provider whose ``get_intraday_bars`` serves canned frames
    (a dict, or a callable symbol -> frame that may raise). The technical-bars
    fetch goes through the provider layer (FMP first), not ``yf.Ticker``."""
    provider = MagicMock()

    def _bars(symbol, lookback_days=None, **_kw):
        return histories(symbol) if callable(histories) else histories[symbol]

    provider.get_intraday_bars.side_effect = _bars
    return provider


class _FakeClock:
    def __init__(self, now=1000.0):
        self.now = now

    def __call__(self):
        return self.now

    def advance(self, seconds):
        self.now += seconds


@pytest.fixture
def clock(monkeypatch):
    c = _FakeClock()
    monkeypatch.setattr(data_engine, "_dividends_clock", c)
    monkeypatch.setattr("data_engine.settings.FUNDAMENTALS_CACHE_TTL_SECONDS", 100)
    monkeypatch.setattr("data_engine.settings.FUNDAMENTALS_NEG_CACHE_TTL_SECONDS", 10)
    return c


# ── Finding A: empty info is no-data ─────────────────────────────────────────

class TestEmptyInfoIsNoData:
    @pytest.mark.parametrize("workers", [1, 4])
    def test_empty_info_marks_no_data_but_is_still_returned(self, monkeypatch, workers):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", workers)
        provider = _provider({"AAPL": {"trailingPE": 20.0}, "MSFT": {"trailingPE": 30.0}})
        sink = PartialResults()
        with patch("data.market_data.get_provider", return_value=provider), \
                patch("data_engine._raw_dividends", side_effect=_dividends_seam(_TickerFactory())):
            out = _engine().fetch_fundamentals_raw(["AAPL", "EMPTY", "MSFT"], sink=sink)

        # Returned exactly as before: the entry exists, with the empty info.
        assert set(out) == {"AAPL", "EMPTY", "MSFT"}
        assert out["EMPTY"]["info"] == {}
        assert "dividends" in out["EMPTY"]
        # ...but the sink knows it is no-data, so salvage cannot count it.
        assert set(sink.snapshot()) == {"AAPL", "MSFT"}
        assert "EMPTY" not in sink.snapshot()
        assert sink.no_data_snapshot() == frozenset({"EMPTY"})

    def test_none_info_is_treated_like_empty(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 1)
        provider = MagicMock()
        provider.get_fundamentals.return_value = None
        sink = PartialResults()
        with patch("data.market_data.get_provider", return_value=provider), \
                patch("data_engine._raw_dividends", side_effect=_dividends_seam(_TickerFactory())):
            out = _engine().fetch_fundamentals_raw(["AAPL"], sink=sink)
        assert out["AAPL"]["info"] == {}
        assert sink.snapshot() == {}
        assert sink.no_data_snapshot() == frozenset({"AAPL"})

    def test_non_empty_info_is_put_unchanged(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 1)
        info = {"trailingPE": 20.0, "dividendYield": 0.0267}
        sink = PartialResults()
        with patch("data.market_data.get_provider", return_value=_provider({"AAPL": info})), \
                patch("data_engine._raw_dividends", side_effect=_dividends_seam(_TickerFactory())):
            out = _engine().fetch_fundamentals_raw(["AAPL"], sink=sink)
        assert out["AAPL"]["info"] == info
        assert sink.snapshot()["AAPL"] is out["AAPL"]
        assert sink.no_data_snapshot() == frozenset()

    def test_no_sink_returns_same_dict_as_before(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 1)
        with patch("data.market_data.get_provider", return_value=_provider({})), \
                patch("data_engine._raw_dividends", side_effect=_dividends_seam(_TickerFactory())):
            out = _engine().fetch_fundamentals_raw(["AAPL"])
        assert out["AAPL"]["info"] == {}

    def test_warning_logged_once_per_empty_symbol(self, monkeypatch, caplog):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 1)
        provider = _provider({"AAPL": {"trailingPE": 20.0}})
        with caplog.at_level(logging.WARNING, logger="Data_Engine"), \
                patch("data.market_data.get_provider", return_value=provider), \
                patch("data_engine._raw_dividends", side_effect=_dividends_seam(_TickerFactory())):
            _engine().fetch_fundamentals_raw(["AAPL", "EMPTY"])
        msgs = [r.getMessage() for r in caplog.records if "No fundamentals from any source" in r.getMessage()]
        assert len(msgs) == 1
        assert "EMPTY" in msgs[0]


# ── Finding B: dividends TTL cache ───────────────────────────────────────────

class TestDividendsCache:
    def _run(self, tickers, factory, info=None):
        info = info if info is not None else {t: {"trailingPE": 1.0} for t in tickers}
        with patch("data.market_data.get_provider", return_value=_provider(info)), \
                patch("data_engine._raw_dividends", side_effect=_dividends_seam(factory)):
            return _engine().fetch_fundamentals_raw(tickers)

    def test_fetched_once_per_symbol_within_ttl(self, monkeypatch, clock):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 4)
        factory = _TickerFactory({"AAPL": _dividend_series(), "MSFT": _dividend_series(4)})
        first = self._run(["AAPL", "MSFT"], factory)
        clock.advance(50)  # inside the 100 s TTL
        second = self._run(["AAPL", "MSFT"], factory)

        assert factory.count("AAPL") == 1
        assert factory.count("MSFT") == 1
        pd.testing.assert_series_equal(first["AAPL"]["dividends"], second["AAPL"]["dividends"])
        pd.testing.assert_series_equal(first["MSFT"]["dividends"], second["MSFT"]["dividends"])
        assert len(second["MSFT"]["dividends"]) == 4

    def test_refetched_after_ttl_expiry(self, monkeypatch, clock):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 1)
        factory = _TickerFactory({"AAPL": _dividend_series()})
        self._run(["AAPL"], factory)
        clock.advance(100)  # exactly at expiry: no longer a hit
        self._run(["AAPL"], factory)
        assert factory.count("AAPL") == 2
        clock.advance(99)
        self._run(["AAPL"], factory)
        assert factory.count("AAPL") == 2

    def test_empty_series_uses_negative_ttl(self, monkeypatch, clock):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 1)
        factory = _TickerFactory({"PAYER": _dividend_series()})  # NOPAY -> empty Series
        self._run(["PAYER", "NOPAY"], factory)
        clock.advance(9)
        self._run(["PAYER", "NOPAY"], factory)
        assert factory.count("NOPAY") == 1  # still inside the 10 s negative TTL
        clock.advance(2)  # 11 s: negative entry expired, positive (100 s) has not
        out = self._run(["PAYER", "NOPAY"], factory)
        assert factory.count("NOPAY") == 2
        assert factory.count("PAYER") == 1
        assert out["NOPAY"]["dividends"].empty
        clock.advance(100)
        self._run(["PAYER", "NOPAY"], factory)
        assert factory.count("PAYER") == 2

    def test_failed_fetch_is_an_empty_series_cached_for_the_negative_ttl(self, monkeypatch, clock):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 1)
        factory = _TickerFactory(raises_for={"AAPL"})
        out = self._run(["AAPL"], factory)
        assert out["AAPL"]["dividends"].empty
        assert out["AAPL"]["info"] == {"trailingPE": 1.0}  # fundamentals still come through
        clock.advance(5)
        self._run(["AAPL"], factory)
        assert factory.count("AAPL") == 1
        clock.advance(6)
        self._run(["AAPL"], factory)
        assert factory.count("AAPL") == 2

    def test_key_is_upper_cased_symbol(self, monkeypatch, clock):
        factory = _TickerFactory({"aapl": _dividend_series()})
        with patch("data_engine._raw_dividends", side_effect=_dividends_seam(factory)):
            data_engine._fetch_dividends_cached("aapl")
            data_engine._fetch_dividends_cached("AAPL")
        assert factory.calls == ["aapl"]  # the second, differently-cased call was a hit

    def test_cache_hit_returns_a_copy_and_stored_series_is_isolated(self, clock):
        factory = _TickerFactory({"AAPL": _dividend_series()})
        with patch("data_engine._raw_dividends", side_effect=_dividends_seam(factory)):
            first = data_engine._fetch_dividends_cached("AAPL")
            first.iloc[0] = 999.0  # consumer mutates what it was handed
            second = data_engine._fetch_dividends_cached("AAPL")
            second.iloc[1] = -1.0
            third = data_engine._fetch_dividends_cached("AAPL")
        assert len(factory.calls) == 1
        pd.testing.assert_series_equal(third, _dividend_series())

    def test_reset_dividends_cache_forces_a_refetch(self, clock):
        factory = _TickerFactory({"AAPL": _dividend_series()})
        with patch("data_engine._raw_dividends", side_effect=_dividends_seam(factory)):
            data_engine._fetch_dividends_cached("AAPL")
            reset_dividends_cache()
            data_engine._fetch_dividends_cached("AAPL")
        assert len(factory.calls) == 2

    def test_zero_ttl_disables_caching(self, monkeypatch, clock):
        monkeypatch.setattr("data_engine.settings.FUNDAMENTALS_CACHE_TTL_SECONDS", 0)
        factory = _TickerFactory({"AAPL": _dividend_series()})
        with patch("data_engine._raw_dividends", side_effect=_dividends_seam(factory)):
            data_engine._fetch_dividends_cached("AAPL")
            data_engine._fetch_dividends_cached("AAPL")
        assert len(factory.calls) == 2

    def test_non_series_value_is_passed_through_and_not_cached(self, clock):
        sentinel = object()
        m = MagicMock()
        m.dividends = sentinel
        with patch("data_engine._raw_dividends", return_value=m.dividends) as fetch:
            assert data_engine._fetch_dividends_cached("AAPL") is sentinel
            assert data_engine._fetch_dividends_cached("AAPL") is sentinel
        assert fetch.call_count == 2

    def test_expired_entries_are_purged_when_the_cache_is_large(self, monkeypatch, clock):
        monkeypatch.setattr(data_engine, "_DIVIDENDS_CACHE_PURGE_THRESHOLD", 3)
        factory = _TickerFactory({s: _dividend_series() for s in ("A", "B", "C", "D")})
        with patch("data_engine._raw_dividends", side_effect=_dividends_seam(factory)):
            for s in ("A", "B", "C"):
                data_engine._fetch_dividends_cached(s)
            clock.advance(101)  # A, B, C all expired
            data_engine._fetch_dividends_cached("D")
        assert set(data_engine._DIVIDENDS_CACHE) == {"D"}


# ── Finding C: honest store-path fallback ────────────────────────────────────

def _yf_style_history(rows=502):
    """A yfinance ``history(period="2y")``-shaped frame: tz-aware daily index
    ending today, plus the extra Dividends / Stock Splits columns."""
    end = pd.Timestamp.now().normalize()
    idx = pd.bdate_range(end=end, periods=rows).tz_localize("America/New_York")
    return pd.DataFrame(
        {
            "Open": 100.0, "High": 101.0, "Low": 99.0, "Close": 100.5,
            "Volume": 1000, "Dividends": 0.0, "Stock Splits": 0.0,
        },
        index=idx,
    )


def _expected_cutoff(lookback_days):
    return pd.Timestamp(
        (pd.Timestamp.now(tz=None) - pd.Timedelta(days=lookback_days)).strftime("%Y-%m-%d")
    )


class TestStoreFallbackWindow:
    @pytest.fixture(autouse=True)
    def _flags(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 4)
        monkeypatch.setattr("data_engine.settings.BARS_BACKFILL_DAYS", 504)

    def _fallback(self, tickers, histories, sink=None, monkeypatch=None):
        with patch("data.market_data.get_provider", return_value=_bars_provider(histories)), \
                patch("data.historical_store.HistoricalStore", side_effect=RuntimeError("db down")):
            return _engine().fetch_technical_raw_cached(tickers, sink=sink)

    def test_fallback_returns_tz_naive_frames_trimmed_to_calendar_window(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.HISTORICAL_STORE_ENABLED", True)
        histories = {"AAPL": _yf_style_history(), "MSFT": _yf_style_history()}
        out = self._fallback(["AAPL", "MSFT"], histories)

        cutoff = _expected_cutoff(504)
        assert set(out) == {"AAPL", "MSFT"}
        for sym, df in out.items():
            raw = histories[sym]
            assert df.index.tz is None
            assert df.index.min() >= cutoff
            expected_rows = int((raw.index.tz_localize(None) >= cutoff).sum())
            assert len(df) == expected_rows
            assert 355 <= len(df) <= 365          # ~361 business days in 504 calendar days
            assert len(df) < len(raw)              # NOT the 2y / ~502-row frame
            # Same values as the raw rows that survive the trim.
            pd.testing.assert_frame_equal(
                df, raw.tz_localize(None).loc[lambda d: d.index >= cutoff]
            )

    def test_sink_holds_the_same_frames_that_are_returned(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.HISTORICAL_STORE_ENABLED", True)
        histories = {"AAPL": _yf_style_history(), "MSFT": _yf_style_history()}
        sink = PartialResults()
        out = self._fallback(["AAPL", "MSFT"], histories, sink=sink)

        snap = sink.snapshot()
        assert set(snap) == set(out) == {"AAPL", "MSFT"}
        for sym in out:
            assert snap[sym] is out[sym]
            assert snap[sym].index.tz is None

    def test_result_order_follows_tickers(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.HISTORICAL_STORE_ENABLED", True)
        tickers = ["ZZZ", "AAA", "MMM"]
        out = self._fallback(tickers, {t: _yf_style_history() for t in tickers})
        assert list(out) == tickers

    def test_frame_entirely_older_than_window_is_omitted_and_marked_no_data(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.HISTORICAL_STORE_ENABLED", True)
        stale_idx = pd.bdate_range(end=pd.Timestamp.now().normalize() - pd.Timedelta(days=800), periods=50)
        stale = _yf_style_history(50)
        stale.index = stale_idx.tz_localize("America/New_York")
        sink = PartialResults()
        out = self._fallback(["AAPL", "STALE"], {"AAPL": _yf_style_history(), "STALE": stale}, sink=sink)

        assert set(out) == {"AAPL"}
        assert set(sink.snapshot()) == {"AAPL"}
        assert sink.no_data_snapshot() == frozenset({"STALE"})

    def test_empty_and_failed_symbols_are_still_no_data(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.HISTORICAL_STORE_ENABLED", True)
        sink = PartialResults()

        def _bars(symbol):
            if symbol == "BOOM":
                raise RuntimeError("boom")
            return _yf_style_history() if symbol == "AAPL" else pd.DataFrame()

        with patch("data.market_data.get_provider", return_value=_bars_provider(_bars)), \
                patch("data.historical_store.HistoricalStore", side_effect=RuntimeError("db down")):
            out = _engine().fetch_technical_raw_cached(["AAPL", "EMPTY", "BOOM"], sink=sink)
        assert set(out) == {"AAPL"}
        assert sink.no_data_snapshot() == frozenset({"EMPTY", "BOOM"})

    def test_closed_sink_starts_nothing_in_the_fallback(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.HISTORICAL_STORE_ENABLED", True)
        sink = PartialResults()
        sink.close()
        provider = _bars_provider({})
        with patch("data.market_data.get_provider", return_value=provider), \
                patch("data.historical_store.HistoricalStore", side_effect=RuntimeError("db down")):
            out = _engine().fetch_technical_raw_cached(["AAPL", "MSFT"], sink=sink)
        assert out == {}
        provider.get_intraday_bars.assert_not_called()

    def test_provider_failure_fallback_is_also_windowed(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.HISTORICAL_STORE_ENABLED", True)
        raw = _yf_style_history()

        # get_provider() itself fails: fetch_technical_raw falls back to a bare
        # YFinanceProvider (the provider layer, never a direct yf.Ticker).
        with patch("data.market_data.YFinanceProvider", return_value=_bars_provider({"AAPL": raw})), \
                patch("data.historical_store.HistoricalStore", return_value=MagicMock()), \
                patch("data.market_data.get_provider", side_effect=RuntimeError("init failed")):
            out = _engine().fetch_technical_raw_cached(["AAPL"])
        assert out["AAPL"].index.tz is None
        assert len(out["AAPL"]) < len(raw)

    def test_fallback_does_not_mutate_the_source_frame(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.HISTORICAL_STORE_ENABLED", True)
        raw = _yf_style_history()
        before = raw.copy()
        self._fallback(["AAPL"], {"AAPL": raw})
        pd.testing.assert_frame_equal(raw, before)
        assert raw.index.tz is not None

    def test_flag_off_path_is_unchanged_tz_aware_full_frame(self, monkeypatch):
        """HISTORICAL_STORE_ENABLED=False intentionally reproduces the pre-store
        behavior: the provider's raw frame, tz-aware, untrimmed."""
        monkeypatch.setattr("data_engine.settings.HISTORICAL_STORE_ENABLED", False)
        raw = _yf_style_history()

        with patch("data.market_data.get_provider", return_value=_bars_provider({"AAPL": raw})), \
                patch("data.historical_store.HistoricalStore") as store:
            out = _engine().fetch_technical_raw_cached(["AAPL"])
            direct = _engine().fetch_technical_raw(["AAPL"])
        store.assert_not_called()
        assert out["AAPL"].index.tz is not None
        assert len(out["AAPL"]) == len(raw) == 502
        pd.testing.assert_frame_equal(out["AAPL"], direct["AAPL"])

    def test_store_path_success_is_untouched(self, monkeypatch):
        """The happy path (store works) never goes through the fallback adapter."""
        monkeypatch.setattr("data_engine.settings.HISTORICAL_STORE_ENABLED", True)
        frame = pd.DataFrame(
            {"Open": [1.0], "High": [2.0], "Low": [0.5], "Close": [1.5], "Volume": [10]},
            index=pd.DatetimeIndex(["2025-01-02"]),
        )
        fake_store = MagicMock()
        fake_store.get_bars_bulk.return_value = {"AAPL": frame}
        provider = MagicMock()
        with patch("data.historical_store.HistoricalStore", return_value=fake_store), \
                patch("data.market_data.get_provider", return_value=provider):
            out = _engine().fetch_technical_raw_cached(["AAPL"])
        assert out["AAPL"] is frame  # not trimmed to a cutoff here: the store owns that window
        provider.get_intraday_bars.assert_not_called()
