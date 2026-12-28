"""
tests/test_market_data.py
=========================
Offline unit tests for data/market_data.py.

All network I/O is monkeypatched.  The suite verifies:
  - Quote dataclass is frozen and fields are typed correctly
  - _QuoteCache honours TTL and eviction
  - YFinanceProvider marks quotes is_stale=True unconditionally
  - YFinanceProvider raises MarketDataError on empty bar response
  - CompositeProvider selects yfinance when MARKET_DATA_PROVIDER is unset
  - CompositeProvider raises RuntimeError on unknown MARKET_DATA_PROVIDER value
    (including 'alpaca', removed 2026-09-30)
  - CompositeProvider caches quotes and avoids redundant provider calls
  - CompositeProvider routes fundamentals to YahooFundamentalsProvider (primary)
    and falls back to raw yfinance .info when the primary returns {}
  - YahooFundamentalsProvider delegates math to compute_fundamentals and degrades
    to {} on any yfinance failure
  - reset_provider() forces re-initialisation on next get_provider() call
"""

import importlib
import math
import os
import sys
import time
from datetime import date, datetime, timezone
from types import SimpleNamespace
from typing import Any, Dict
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

# A current quote time: an FMP quote from before the last session reads as frozen.
_NOW_TS = int(time.time())

# ---------------------------------------------------------------------------
# Helpers to reset the module-level singleton between tests
# ---------------------------------------------------------------------------

def _reload_module():
    """Re-import data.market_data to clear the _default_provider singleton."""
    import data.market_data as md
    md.reset_provider()
    return md


def _make_fake_quote(symbol: str, source: str):
    """A minimal, valid ``Quote`` for stubbing a chain member's return value
    in the FMP quote/bars fallback-chain tests below."""
    from data.market_data import Quote
    return Quote(
        symbol=symbol, price=100.0, bid=float("nan"), ask=float("nan"),
        timestamp=datetime.now(timezone.utc), is_stale=True, source=source,
    )


def _make_fake_bars_df() -> pd.DataFrame:
    """A minimal, valid OHLCV bars DataFrame (already in the ABC's bar-shape
    contract) for stubbing a chain member's return value.

    Ends on the latest business day up to today (wall clock): a frame ending
    on a fixed past date would read as a FROZEN FMP frame to the bars chain's
    staleness check (more than two completed NYSE sessions behind) and make
    it try the real yfinance fallback."""
    idx = pd.bdate_range(end=pd.Timestamp.now().normalize(), periods=5)
    return pd.DataFrame(
        {
            "Open": [100.0] * 5, "High": [101.0] * 5, "Low": [99.0] * 5,
            "Close": [100.5] * 5, "Volume": [1000] * 5,
        },
        index=idx,
    )


class _FakeFastInfo:
    """Stand-in for yfinance's real ``FastInfo`` scraper object.

    Real ``FastInfo`` exposes ``last_price``/``previous_close`` ONLY as
    attributes -- its dict-style ``.get()`` recognizes just its camelCase
    keys (``lastPrice``/``previousClose``), so ``fi.get("last_price")``
    silently returns ``None`` on the real object even though it looks like
    it should work. A mock that only implements ``.get()`` with snake_case
    keys (the bug this class replaces) would mask that exact regression.
    ``shares`` has no underscore so the real object's ``.get()`` does
    recognize it verbatim -- reproduced here for the fundamentals path.
    """

    def __init__(self, last_price=None, previous_close=None, bid=None, ask=None, shares=None):
        self.last_price = last_price
        self.previous_close = previous_close
        self.bid = bid
        self.ask = ask
        self.shares = shares

    def get(self, key, default=None):
        return self.shares if key == "shares" else default


# ---------------------------------------------------------------------------
# 1. Quote dataclass
# ---------------------------------------------------------------------------

class TestQuote:
    def _make_quote(self, **overrides):
        from data.market_data import Quote
        defaults = dict(
            symbol="AAPL",
            price=175.0,
            bid=174.9,
            ask=175.1,
            timestamp=datetime.now(timezone.utc),
            is_stale=False,
            source="fmp",
        )
        defaults.update(overrides)
        return Quote(**defaults)

    def test_frozen(self):
        from data.market_data import Quote
        q = self._make_quote()
        with pytest.raises(Exception):   # frozen dataclass raises FrozenInstanceError
            q.price = 0.0  # type: ignore[misc]

    def test_symbol_preserved(self):
        q = self._make_quote(symbol="MSFT")
        assert q.symbol == "MSFT"

    def test_source_field(self):
        q = self._make_quote(source="yfinance")
        assert q.source == "yfinance"

    def test_is_stale_bool(self):
        q = self._make_quote(is_stale=True)
        assert q.is_stale is True


# ---------------------------------------------------------------------------
# 2. _QuoteCache
# ---------------------------------------------------------------------------

class TestQuoteCache:
    def _make_quote(self, symbol="AAPL", price=100.0, is_stale=False, source="fmp"):
        from data.market_data import Quote
        return Quote(
            symbol=symbol, price=price, bid=99.9, ask=100.1,
            timestamp=datetime.now(timezone.utc), is_stale=is_stale, source=source,
        )

    def test_miss_on_empty(self):
        from data.market_data import _QuoteCache
        cache = _QuoteCache(ttl_seconds=30)
        assert cache.get("AAPL") is None

    def test_put_then_get(self):
        from data.market_data import _QuoteCache
        cache = _QuoteCache(ttl_seconds=30)
        q = self._make_quote()
        cache.put(q)
        assert cache.get("AAPL") is q

    def test_ttl_expiry(self):
        from data.market_data import _QuoteCache
        cache = _QuoteCache(ttl_seconds=0.1)
        q = self._make_quote()
        cache.put(q)
        # Advance time past TTL
        time.sleep(0.15)
        assert cache.get("AAPL") is None

    def test_invalidate(self):
        from data.market_data import _QuoteCache
        cache = _QuoteCache(ttl_seconds=30)
        q = self._make_quote()
        cache.put(q)
        cache.invalidate("AAPL")
        assert cache.get("AAPL") is None

    def test_clear(self):
        from data.market_data import _QuoteCache
        cache = _QuoteCache(ttl_seconds=30)
        cache.put(self._make_quote("AAPL"))
        cache.put(self._make_quote("MSFT"))
        cache.clear()
        assert cache.get("AAPL") is None
        assert cache.get("MSFT") is None

    def test_multiple_symbols_independent(self):
        from data.market_data import _QuoteCache
        cache = _QuoteCache(ttl_seconds=30)
        qa = self._make_quote("AAPL", price=100.0)
        qb = self._make_quote("MSFT", price=200.0)
        cache.put(qa)
        cache.put(qb)
        assert cache.get("AAPL").price == 100.0
        assert cache.get("MSFT").price == 200.0


# (Section 3, AlpacaProvider, was removed with Alpaca on 2026-09-30; the
# provider is archived at legacy/data/alpaca_provider.py and its tests went
# with it.)


# ---------------------------------------------------------------------------
# 4. YFinanceProvider
# ---------------------------------------------------------------------------

class TestYFinanceProvider:
    def _mock_fast_info(self, last_price=150.0, bid=149.9, ask=150.1):
        return _FakeFastInfo(last_price=last_price, bid=bid, ask=ask)

    def test_is_stale_always_true(self):
        from data.market_data import YFinanceProvider
        provider = YFinanceProvider()
        mock_ticker = MagicMock()
        mock_ticker.fast_info = self._mock_fast_info()
        with patch("yfinance.Ticker", return_value=mock_ticker):
            q = provider.get_latest_quote("AAPL")
        assert q.is_stale is True

    def test_source_is_yfinance(self):
        from data.market_data import YFinanceProvider
        provider = YFinanceProvider()
        mock_ticker = MagicMock()
        mock_ticker.fast_info = self._mock_fast_info()
        with patch("yfinance.Ticker", return_value=mock_ticker):
            q = provider.get_latest_quote("AAPL")
        assert q.source == "yfinance"

    def test_get_latest_quote_reads_price_from_fast_info_attributes(self):
        """Regression: FastInfo.get("last_price") always returns None on the
        real object (only its camelCase keys are dict-gettable); the price
        must come from attribute access instead, or every quote degrades to
        NaN and everything downstream (options matrix, etc.) goes blank."""
        from data.market_data import YFinanceProvider
        provider = YFinanceProvider()
        mock_ticker = MagicMock()
        mock_ticker.fast_info = self._mock_fast_info(last_price=150.0, bid=149.9, ask=150.1)
        with patch("yfinance.Ticker", return_value=mock_ticker):
            q = provider.get_latest_quote("AAPL")
        assert q.price == 150.0
        assert q.bid == 149.9
        assert q.ask == 150.1

    def test_get_latest_quote_falls_back_to_previous_close(self):
        from data.market_data import YFinanceProvider
        provider = YFinanceProvider()
        mock_ticker = MagicMock()
        mock_ticker.fast_info = _FakeFastInfo(last_price=None, previous_close=142.0)
        with patch("yfinance.Ticker", return_value=mock_ticker):
            q = provider.get_latest_quote("AAPL")
        assert q.price == 142.0

    def test_get_latest_quote_raises_when_no_usable_price(self):
        """No usable price is a MarketDataError, never a Quote with
        price=NaN (which the composite cached and served for its TTL).
        This test used to pin the NaN-price Quote; see
        docs/known_issues/yfinance_quote_nan_price_cached_2026_11.md."""
        from data.market_data import MarketDataError, YFinanceProvider
        provider = YFinanceProvider()
        mock_ticker = MagicMock()
        mock_ticker.fast_info = _FakeFastInfo(last_price=None, previous_close=None)
        with patch("yfinance.Ticker", return_value=mock_ticker):
            with pytest.raises(MarketDataError, match="no usable price"):
                provider.get_latest_quote("AAPL")

    def test_quote_raises_market_data_error_on_exception(self):
        from data.market_data import YFinanceProvider, MarketDataError
        provider = YFinanceProvider()
        with patch("yfinance.Ticker", side_effect=RuntimeError("rate limit")):
            with pytest.raises(MarketDataError):
                provider.get_latest_quote("AAPL")

    def test_get_intraday_bars_correct_columns(self):
        from data.market_data import YFinanceProvider
        provider = YFinanceProvider()
        dates = pd.date_range("2025-01-01", periods=5)
        df = pd.DataFrame(
            {"Open": [100.0]*5, "High": [101.0]*5, "Low": [99.0]*5,
             "Close": [100.5]*5, "Volume": [1000]*5},
            index=dates,
        )
        mock_ticker = MagicMock()
        mock_ticker.history.return_value = df
        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = provider.get_intraday_bars("AAPL", lookback_days=5)

        assert list(result.columns) == ["Open", "High", "Low", "Close", "Volume"]
        assert result.index.tz is None

    def test_get_intraday_bars_raises_on_empty(self):
        from data.market_data import YFinanceProvider, MarketDataError
        provider = YFinanceProvider()
        mock_ticker = MagicMock()
        mock_ticker.history.return_value = pd.DataFrame()
        with patch("yfinance.Ticker", return_value=mock_ticker):
            with pytest.raises(MarketDataError):
                provider.get_intraday_bars("AAPL", lookback_days=5)

    def test_get_intraday_bars_hourly_interval_keeps_intraday_timestamp(self):
        """Phase-1 audit item B2: interval='1h' must not normalize the index
        to midnight, and must pass interval='1h' through to yfinance."""
        from data.market_data import YFinanceProvider
        provider = YFinanceProvider()
        timestamps = pd.date_range("2025-01-02 09:30", periods=5, freq="h")
        df = pd.DataFrame(
            {"Open": [100.0] * 5, "High": [101.0] * 5, "Low": [99.0] * 5,
             "Close": [100.5] * 5, "Volume": [1000] * 5},
            index=timestamps,
        )
        mock_ticker = MagicMock()
        mock_ticker.history.return_value = df
        with patch("yfinance.Ticker", return_value=mock_ticker):
            result = provider.get_intraday_bars("AAPL", lookback_days=5, interval="1h")

        assert list(result.columns) == ["Open", "High", "Low", "Close", "Volume"]
        assert result.index.tz is None
        # Real intraday timestamps preserved (not collapsed to one row/day).
        assert result.index[0].hour == 9 and result.index[0].minute == 30
        mock_ticker.history.assert_called_once()
        _, call_kwargs = mock_ticker.history.call_args
        assert call_kwargs.get("interval") == "1h"

    def test_get_intraday_bars_unsupported_interval_raises(self):
        from data.market_data import YFinanceProvider, MarketDataError
        provider = YFinanceProvider()
        with pytest.raises(MarketDataError):
            provider.get_intraday_bars("AAPL", lookback_days=5, interval="5m")

    def test_get_fundamentals_returns_info_dict(self):
        from data.market_data import YFinanceProvider
        provider = YFinanceProvider()
        mock_ticker = MagicMock()
        mock_ticker.info = {"trailingPE": 28.5, "shortName": "Apple Inc.",
                            "currency": "USD", "financialCurrency": "USD"}
        with patch("yfinance.Ticker", return_value=mock_ticker):
            fund = provider.get_fundamentals("AAPL")
        assert fund.get("trailingPE") == 28.5

    def test_get_fundamentals_returns_empty_on_error(self):
        from data.market_data import YFinanceProvider
        provider = YFinanceProvider()
        with patch("yfinance.Ticker", side_effect=RuntimeError("rate limit")):
            fund = provider.get_fundamentals("AAPL")
        assert fund == {}


# ---------------------------------------------------------------------------
# 5b. YahooFundamentalsProvider (primary fundamentals source)
# ---------------------------------------------------------------------------

class TestYahooFundamentalsProvider:
    """YahooFundamentalsProvider is an I/O shell over compute_fundamentals.

    yfinance is not installed in this environment, so we register a stub
    ``yfinance`` module in sys.modules (the provider imports it lazily inside
    ``get_fundamentals`` / ``_spy_returns``).
    """

    def _annual(self):
        dates = pd.to_datetime(["2025-12-31", "2024-12-31"])
        return pd.DataFrame(
            {dates[0]: [200.0, 1000.0], dates[1]: [180.0, 900.0]},
            index=["Net Income", "Total Revenue"],
        )

    def _quarterly(self):
        dates = pd.to_datetime(
            ["2025-12-31", "2025-09-30", "2025-06-30", "2025-03-31"]
        )
        return pd.DataFrame(
            {d: [50.0, 250.0, 0.5] for d in dates},
            index=["Net Income", "Total Revenue", "Diluted EPS"],
        )

    def _balance_sheet(self):
        dates = pd.to_datetime(["2025-12-31", "2024-12-31"])
        return pd.DataFrame(
            {
                dates[0]: [1000.0, 1500.0, 800.0, 400.0],
                dates[1]: [900.0, 1400.0, 700.0, 350.0],
            },
            index=[
                "Stockholders Equity", "Total Debt",
                "Current Assets", "Current Liabilities",
            ],
        )

    def _dividends(self):
        # Dated relative to today: compute_fundamentals anchors the trailing
        # 365-day dividend window at NOW (not at the last payment), so fixed
        # calendar dates would age out of the window and read as a 0.0 yield.
        today = pd.Timestamp.now().normalize()
        return pd.Series(
            [1.0, 1.0, 1.0, 1.0],
            index=pd.DatetimeIndex(
                [today - pd.Timedelta(days=d) for d in (300, 210, 120, 30)]
            ),
        )

    def _history(self):
        idx = pd.date_range("2024-01-01", periods=80, freq="B", tz="UTC")
        return pd.DataFrame({"Close": [100.0 + i * 0.1 for i in range(80)]}, index=idx)

    def _make_ticker(self):
        m = MagicMock()
        m.info = {
            "sector": "Technology",
            "shortName": "Apple Inc.",
            "longName": "Apple Inc.",
            "sharesOutstanding": 100.0,
        }
        m.fast_info = _FakeFastInfo(last_price=150.0, previous_close=149.0, shares=100.0)
        m.income_stmt = self._annual()
        m.quarterly_income_stmt = self._quarterly()
        m.balance_sheet = self._balance_sheet()
        m.quarterly_balance_sheet = self._balance_sheet()
        m.cashflow = pd.DataFrame()
        m.quarterly_cashflow = pd.DataFrame()
        m.dividends = self._dividends()
        m.institutional_holders = None
        m.history.return_value = self._history()
        return m

    def _install_yf(self, monkeypatch, ticker_factory):
        import types
        fake = types.ModuleType("yfinance")
        fake.Ticker = ticker_factory
        monkeypatch.setitem(sys.modules, "yfinance", fake)

    def test_failed_spy_fetch_is_not_repeated_per_symbol(self, monkeypatch):
        """Regression (bug_sweep_data_layer_2026_11): a failed SPY fetch left
        no timestamp, so every following symbol re-downloaded SPY."""
        from data.market_data import YahooFundamentalsProvider
        calls = []

        class _T:
            def history(self, **kw):
                calls.append(kw)
                raise RuntimeError("yahoo down")

        self._install_yf(monkeypatch, lambda symbol: _T())
        provider = YahooFundamentalsProvider()
        for _ in range(5):
            assert provider._spy_returns() is None
        assert len(calls) == 1
        provider.clear_spy_cache()
        provider._spy_returns()
        assert len(calls) == 2

    def test_concurrent_cold_spy_fetch_happens_once(self, monkeypatch):
        import threading as _threading
        import numpy as np
        from data.market_data import YahooFundamentalsProvider
        calls = []
        idx = pd.date_range("2024-01-01", periods=30, freq="B")

        class _T:
            def history(self, **kw):
                calls.append(kw)
                time.sleep(0.05)
                return pd.DataFrame({"Close": np.linspace(400, 430, len(idx))}, index=idx)

        self._install_yf(monkeypatch, lambda symbol: _T())
        provider = YahooFundamentalsProvider()
        barrier = _threading.Barrier(5)

        results = []

        def _w():
            barrier.wait()
            results.append(provider._spy_returns())

        threads = [_threading.Thread(target=_w) for _ in range(5)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        assert len(calls) == 1
        # Every waiter reads the one fetched series, not None.
        assert len(results) == 5
        assert all(r is not None and len(r) == len(idx) - 1 for r in results)

    def test_source_constant(self):
        from data.market_data import YahooFundamentalsProvider
        assert YahooFundamentalsProvider.SOURCE == "yahoo_computed"
        assert YahooFundamentalsProvider().source_name == "yahoo_computed"

    def test_get_fundamentals_returns_dividend_yield_fraction(self, monkeypatch):
        from data.market_data import YahooFundamentalsProvider
        ticker = self._make_ticker()
        self._install_yf(monkeypatch, lambda symbol: ticker)

        provider = YahooFundamentalsProvider()
        fund = provider.get_fundamentals("AAPL")

        assert isinstance(fund, dict)
        # dividendYield emitted as a FRACTION (4.00 / 150 ~= 0.0267), not 2.67.
        assert fund["dividendYield"] == pytest.approx(4.0 / 150.0, abs=1e-4)
        assert fund["dividendYield"] < 1.0
        # Sanity: a couple of straight-through / computed values.
        assert fund["currentPrice"] == pytest.approx(150.0, abs=1e-9)
        assert fund["debtToEquity"] == pytest.approx(150.0, abs=1e-6)
        assert fund["shortName"] == "Apple Inc."

    def test_get_fundamentals_returns_empty_on_total_failure(self, monkeypatch):
        from data.market_data import YahooFundamentalsProvider
        # Ticker construction itself blows up -> dead-letter to {}.
        self._install_yf(
            monkeypatch,
            MagicMock(side_effect=RuntimeError("network down")),
        )
        provider = YahooFundamentalsProvider()
        assert provider.get_fundamentals("AAPL") == {}


# ---------------------------------------------------------------------------
# 6. CompositeProvider selection
# ---------------------------------------------------------------------------

class TestCompositeProviderSelection:
    """Verifies provider auto-selection based on settings.settings fields.

    Patches ``settings.settings`` directly (NOT ``os.environ``) -- pydantic-
    settings' ``env_file=".env"`` loading populates ``settings.settings``
    but does not copy values into the real ``os.environ``, so a test that
    only mutates ``os.environ`` would pass even if ``CompositeProvider``
    regressed back to reading ``os.environ.get(...)`` directly. See the
    2026-07 ``os.environ`` -> ``settings.settings`` fix (mirrors the
    the ``os.environ``-vs-settings precedent).
    """

    def _patched(self, **overrides):
        base = dict(
            MARKET_DATA_PROVIDER=None,
            FUNDAMENTALS_SOURCE="yahoo",
        )
        base.update(overrides)
        return patch.multiple("settings.settings", **base)

    def test_selects_yfinance_when_provider_unset(self):
        from data.market_data import CompositeProvider, YFinanceProvider
        with self._patched():
            cp = CompositeProvider()
        assert isinstance(cp._quote_provider, YFinanceProvider)

    def test_explicit_yfinance_selects_yfinance(self):
        from data.market_data import CompositeProvider, YFinanceProvider
        with self._patched(MARKET_DATA_PROVIDER="yfinance"):
            cp = CompositeProvider()
        assert isinstance(cp._quote_provider, YFinanceProvider)

    def test_removed_alpaca_provider_value_raises(self):
        """'alpaca' was removed 2026-09-30. A stale .env value must fail
        loudly as an unknown provider, never silently degrade to another
        backend the operator did not choose."""
        from data.market_data import CompositeProvider
        with self._patched(MARKET_DATA_PROVIDER="alpaca"):
            with pytest.raises(RuntimeError, match="Unknown MARKET_DATA_PROVIDER"):
                CompositeProvider()

    def test_unknown_provider_raises(self):
        with self._patched(MARKET_DATA_PROVIDER="bloomberg"):
            from data.market_data import CompositeProvider
            with pytest.raises(RuntimeError, match="Unknown MARKET_DATA_PROVIDER"):
                CompositeProvider()

    def test_is_realtime_false_for_yfinance(self):
        from data.market_data import CompositeProvider
        with self._patched():
            cp = CompositeProvider()
        assert cp.is_realtime is False

    def test_quote_source_string(self):
        from data.market_data import CompositeProvider
        with self._patched():
            cp = CompositeProvider()
        assert cp.quote_source == "yfinance"

    def test_settings_object_alone_selects_fmp_without_os_environ(self):
        """Regression: provider selection must come from settings.settings,
        never os.environ. os.environ is deliberately blanked here so a
        regression back to os.environ.get() would silently fall through to
        yfinance instead of honouring the settings.settings values an
        operator set only in .env."""
        from data.market_data import CompositeProvider, FMPProvider

        with patch.dict(
            os.environ,
            {"MARKET_DATA_PROVIDER": "", "FMP_API_KEY": ""},
            clear=False,
        ), self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
        ):
            cp = CompositeProvider()

        assert isinstance(cp._quote_provider, FMPProvider)


# ---------------------------------------------------------------------------
# 6b. Provider provenance class attributes (SOURCE / IS_REALTIME)
# ---------------------------------------------------------------------------

class TestProviderProvenanceAttributes:
    """``CompositeProvider.is_realtime`` / ``.quote_source`` used to be two
    hardcoded ``isinstance(self._quote_provider, <realtime provider>)`` ternaries.
    That is fine for exactly two backends and silently wrong for a third:
    ``quote_source`` would report the literal string ``"yfinance"`` for a quote
    served by ANY other provider, and that string is dashboard / Google Sheet
    attribution -- a mislabeling bug, not a cosmetic one.

    Both now read the provider's own ``SOURCE`` / ``IS_REALTIME`` class
    attributes. These two tests pin the EQUIVALENCE for the two backends that
    exist today, which is the whole safety claim of that refactor.
    """

    def _patched(self, **overrides):
        base = dict(
            MARKET_DATA_PROVIDER=None,
            FUNDAMENTALS_SOURCE="yahoo",
        )
        base.update(overrides)
        return patch.multiple("settings.settings", **base)

    def test_fmp_reports_source_fmp(self):
        from data.market_data import CompositeProvider, FMPProvider

        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
            FMP_QUOTES_ENABLED=True, FMP_QUOTES_REALTIME=True,
        ):
            cp = CompositeProvider()

        assert isinstance(cp._quote_provider, FMPProvider)
        assert (cp.is_realtime, cp.quote_source) == (True, "fmp")

    def test_yfinance_reports_realtime_false_and_source_yfinance(self):
        from data.market_data import CompositeProvider, YFinanceProvider

        with self._patched():
            cp = CompositeProvider()

        assert isinstance(cp._quote_provider, YFinanceProvider)
        assert (cp.is_realtime, cp.quote_source) == (False, "yfinance")

    def test_abc_declares_safe_defaults(self):
        """A provider that forgets to declare them must degrade to "unknown"
        and NOT-realtime -- never to a confident wrong attribution, and never
        to an optimistic real-time claim for a delayed feed."""
        from data.market_data import MarketDataProvider

        assert MarketDataProvider.SOURCE == "unknown"
        assert MarketDataProvider.IS_REALTIME is False

    def test_accessors_tolerate_a_ducktyped_provider_without_the_attributes(self):
        """``CompositeProvider`` is built via ``__new__`` in several tests and
        some providers (``YahooFundamentalsProvider``) are duck-typed rather
        than ABC subclasses, so both accessors must use ``getattr`` with a
        default rather than assuming the attribute exists."""
        from data.market_data import CompositeProvider

        cp = CompositeProvider.__new__(CompositeProvider)
        cp._quote_provider = SimpleNamespace()  # no SOURCE, no IS_REALTIME

        assert cp.is_realtime is False
        assert cp.quote_source == "unknown"


# ---------------------------------------------------------------------------
# 7. CompositeProvider caching behaviour
# ---------------------------------------------------------------------------

class TestCompositeProviderCache:
    def _make_cp(self, quote_ttl=30):
        """Return a CompositeProvider with a mocked YFinanceProvider."""
        from data.market_data import CompositeProvider, Quote, YFinanceProvider
        cp = CompositeProvider.__new__(CompositeProvider)
        from data.market_data import _QuoteCache
        cp._cache = _QuoteCache(ttl_seconds=quote_ttl)

        mock_provider = MagicMock(spec=YFinanceProvider)
        mock_provider.get_latest_quote = MagicMock(
            return_value=Quote(
                symbol="AAPL", price=150.0, bid=149.9, ask=150.1,
                timestamp=datetime.now(timezone.utc), is_stale=True, source="yfinance",
            )
        )
        mock_provider.get_intraday_bars = MagicMock(
            return_value=pd.DataFrame(
                {"Open": [100.0], "High": [101.0], "Low": [99.0],
                 "Close": [100.5], "Volume": [1000]},
                index=pd.DatetimeIndex(["2025-01-01"]),
            )
        )
        mock_provider.get_fundamentals = MagicMock(return_value={})
        cp._quote_provider = mock_provider
        # Fundamentals now route to YahooFundamentalsProvider (primary), not a vendor SDK.
        from data.market_data import YahooFundamentalsProvider
        cp._fundamentals_provider = MagicMock(spec=YahooFundamentalsProvider)
        cp._fundamentals_provider.get_fundamentals.return_value = {}
        return cp, mock_provider

    def test_cache_deduplicates_calls(self):
        cp, mock_provider = self._make_cp()
        q1 = cp.get_latest_quote("AAPL")
        q2 = cp.get_latest_quote("AAPL")
        assert mock_provider.get_latest_quote.call_count == 1
        assert q1 is q2

    def test_logs_quote_cache_hit_and_miss(self, caplog):
        import logging
        cp, mock_provider = self._make_cp()
        with caplog.at_level(logging.DEBUG, logger="data.market_data"):
            cp.get_latest_quote("AAPL")  # miss
            cp.get_latest_quote("AAPL")  # hit
        messages = [r.message for r in caplog.records]
        assert any("quote cache MISS for AAPL" in m for m in messages)
        assert any("quote cache HIT for AAPL" in m for m in messages)

    def test_logs_bars_cache_hit_and_miss(self, caplog):
        import logging
        cp, mock_provider = self._make_cp()
        with caplog.at_level(logging.DEBUG, logger="data.market_data"):
            cp.get_intraday_bars("AAPL")  # miss
            cp.get_intraday_bars("AAPL")  # hit
        messages = [r.message for r in caplog.records]
        assert any("bars cache MISS for AAPL" in m for m in messages)
        assert any("bars cache HIT for AAPL" in m for m in messages)

    def test_invalidate_forces_refetch(self):
        cp, mock_provider = self._make_cp()
        cp.get_latest_quote("AAPL")
        cp.invalidate_quote("AAPL")
        cp.get_latest_quote("AAPL")
        assert mock_provider.get_latest_quote.call_count == 2

    def test_clear_forces_refetch(self):
        cp, mock_provider = self._make_cp()
        cp.get_latest_quote("AAPL")
        cp.clear_quote_cache()
        cp.get_latest_quote("AAPL")
        assert mock_provider.get_latest_quote.call_count == 2

    def test_fundamentals_fallback_to_yfinance_when_primary_empty(self):
        """When the primary (Yahoo) provider returns {}, the composite falls back
        to raw yfinance .info via YFinanceProvider.get_fundamentals."""
        from data.market_data import CompositeProvider
        cp = CompositeProvider.__new__(CompositeProvider)
        from data.market_data import (
            _QuoteCache,
            YahooFundamentalsProvider,
            YFinanceProvider,
        )
        cp._cache = _QuoteCache(ttl_seconds=30)
        cp._quote_provider = MagicMock()

        mock_primary = MagicMock(spec=YahooFundamentalsProvider)
        mock_primary.get_fundamentals.return_value = {}
        cp._fundamentals_provider = mock_primary

        yf_fund = {"trailingPE": 28.5}
        with patch.object(YFinanceProvider, "get_fundamentals", return_value=yf_fund):
            result = cp.get_fundamentals("AAPL")

        # Primary was consulted first, then the yfinance .info fallback fired.
        mock_primary.get_fundamentals.assert_called_once()
        assert result == yf_fund

    def test_fundamentals_fallback_logs_a_warning(self, caplog):
        """The silent emergency fallback to yfinance .info must be logged --
        an operator needs to know the primary fundamentals source failed."""
        import logging
        from data.market_data import CompositeProvider
        cp = CompositeProvider.__new__(CompositeProvider)
        from data.market_data import (
            _QuoteCache,
            _FundamentalsCache,
            YahooFundamentalsProvider,
            YFinanceProvider,
        )
        cp._cache = _QuoteCache(ttl_seconds=30)
        cp._quote_provider = MagicMock()
        cp._fundamentals_cache = _FundamentalsCache(ttl_seconds=21600, neg_ttl_seconds=900)

        mock_primary = MagicMock(spec=YahooFundamentalsProvider)
        mock_primary.get_fundamentals.return_value = {}
        cp._fundamentals_provider = mock_primary

        with caplog.at_level(logging.WARNING, logger="data.market_data"), \
             patch.object(YFinanceProvider, "get_fundamentals", return_value={"trailingPE": 28.5}):
            cp.get_fundamentals("AAPL")

        assert any("falling back to raw yfinance" in r.message for r in caplog.records)

    def test_fundamentals_uses_primary_when_non_empty(self):
        """When the primary (Yahoo) provider returns data, the composite uses it
        and never touches the yfinance .info fallback."""
        from data.market_data import CompositeProvider
        cp = CompositeProvider.__new__(CompositeProvider)
        from data.market_data import (
            _QuoteCache,
            YahooFundamentalsProvider,
            YFinanceProvider,
        )
        cp._cache = _QuoteCache(ttl_seconds=30)
        cp._quote_provider = MagicMock()

        primary_fund = {"dividendYield": 0.0267, "trailingPE": 30.0}
        mock_primary = MagicMock(spec=YahooFundamentalsProvider)
        mock_primary.get_fundamentals.return_value = primary_fund
        cp._fundamentals_provider = mock_primary

        with patch.object(
            YFinanceProvider, "get_fundamentals", return_value={"trailingPE": 999.0}
        ) as yf_fallback:
            result = cp.get_fundamentals("AAPL")

        assert result == primary_fund
        yf_fallback.assert_not_called()


class TestCompositeProviderLatencyTracking:
    """CompositeProvider.get_latest_quote's best-effort hook into
    market_data_latency.py — see that module's docstring and settings.py's
    MARKET_DATA_LATENCY_TRACKING_ENABLED for the full design rationale."""

    def _make_cp(self, quote_ttl=30):
        from data.market_data import CompositeProvider, Quote, YFinanceProvider, _QuoteCache
        cp = CompositeProvider.__new__(CompositeProvider)
        cp._cache = _QuoteCache(ttl_seconds=quote_ttl)
        mock_provider = MagicMock(spec=YFinanceProvider)
        mock_provider.get_latest_quote = MagicMock(
            return_value=Quote(
                symbol="AAPL", price=150.0, bid=149.9, ask=150.1,
                timestamp=datetime.now(timezone.utc), is_stale=True, source="yfinance",
            )
        )
        cp._quote_provider = mock_provider
        return cp, mock_provider

    def test_disabled_by_default_records_nothing(self):
        import market_data_latency
        market_data_latency.get_ring().clear()
        cp, _ = self._make_cp()

        with patch("settings.settings.MARKET_DATA_LATENCY_TRACKING_ENABLED", False):
            cp.get_latest_quote("AAPL")

        assert market_data_latency.get_ring().samples() == []

    def test_enabled_records_exactly_one_sample_per_real_fetch(self):
        import market_data_latency
        market_data_latency.get_ring().clear()
        cp, mock_provider = self._make_cp()

        with patch("settings.settings.MARKET_DATA_LATENCY_TRACKING_ENABLED", True):
            cp.get_latest_quote("AAPL")  # cache miss -> real fetch -> 1 sample
            cp.get_latest_quote("AAPL")  # cache hit -> no additional sample

        samples = market_data_latency.get_ring().samples()
        assert len(samples) == 1
        assert samples[0].symbol == "AAPL"
        assert samples[0].source == "yfinance"
        assert samples[0].is_stale is True
        assert mock_provider.get_latest_quote.call_count == 1

    def test_latency_write_failure_never_breaks_the_quote_fetch(self):
        """A raising recorder must never propagate into get_latest_quote's
        return value -- CONSTRAINT #6, best-effort per this hook's own
        try/except-log-and-continue shape (mirrors pipeline/production_steps
        .py's identical pattern for CapAuditStore.record_cap_events)."""
        import market_data_latency
        cp, _ = self._make_cp()

        with patch("settings.settings.MARKET_DATA_LATENCY_TRACKING_ENABLED", True):
            with patch.object(
                market_data_latency, "record_quote_latency", side_effect=RuntimeError("boom")
            ):
                quote = cp.get_latest_quote("AAPL")

        assert quote.symbol == "AAPL"
        assert quote.price == 150.0


# ---------------------------------------------------------------------------
# 8. get_provider / reset_provider singleton
# ---------------------------------------------------------------------------

class TestSingleton:
    def test_singleton_returns_same_instance(self):
        from data.market_data import get_provider, reset_provider
        reset_provider()
        with patch.multiple("settings.settings", MARKET_DATA_PROVIDER=None, FUNDAMENTALS_SOURCE="yahoo"):
            p1 = get_provider()
            p2 = get_provider()
        assert p1 is p2

    def test_reset_forces_new_instance(self):
        from data.market_data import get_provider, reset_provider
        reset_provider()
        with patch.multiple("settings.settings", MARKET_DATA_PROVIDER=None, FUNDAMENTALS_SOURCE="yahoo"):
            p1 = get_provider()
        reset_provider()
        with patch.multiple("settings.settings", MARKET_DATA_PROVIDER=None, FUNDAMENTALS_SOURCE="yahoo"):
            p2 = get_provider()
        assert p1 is not p2

    @pytest.mark.parametrize(
        "getter_name, reset_name, class_name",
        [
            ("get_provider", "reset_provider", "CompositeProvider"),
            ("get_options_provider", "reset_options_provider", "CompositeOptionsProvider"),
        ],
    )
    def test_concurrent_first_access_builds_one_instance(
        self, monkeypatch, getter_name, reset_name, class_name
    ):
        """Regression (bug sweep 2026-11, data layer): ``get_bars_bulk`` runs
        ``get_bars -> _resolve_provider(None) -> get_provider()`` on up to
        ``DATA_FETCH_MAX_CONCURRENCY`` worker threads. With an unlocked
        check-then-set, a cold process built one CompositeProvider per racing
        thread and kept only the last, so every other thread's quote/bars/
        fundamentals caches were thrown away. All threads must share one."""
        import threading
        import data.market_data as md

        built = []

        class _SlowProvider:
            def __init__(self):
                built.append(self)
                time.sleep(0.05)  # widen the window between the check and the set

        getattr(md, reset_name)()
        monkeypatch.setattr(md, class_name, _SlowProvider)
        getter = getattr(md, getter_name)
        n = 8
        barrier = threading.Barrier(n)
        got = []

        def _worker():
            barrier.wait()
            got.append(getter())

        threads = [threading.Thread(target=_worker) for _ in range(n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=10)
        try:
            assert len(got) == n
            assert len(built) == 1, f"{len(built)} instances built for {n} concurrent first calls"
            assert all(p is got[0] for p in got)
        finally:
            getattr(md, reset_name)()


# ---------------------------------------------------------------------------
# 9. Fundamentals cache
# ---------------------------------------------------------------------------

class TestFundamentalsCache:
    """Verifies positive AND empty fundamentals are cached with TTL semantics."""

    def test_cache_returns_empty_dict_on_miss(self):
        from data.market_data import _FundamentalsCache
        c = _FundamentalsCache(ttl_seconds=60)
        assert c.get("AAPL") is None

    def test_cache_round_trip(self):
        from data.market_data import _FundamentalsCache
        c = _FundamentalsCache(ttl_seconds=60)
        c.put("AAPL", {"trailingPE": 28.5})
        cached = c.get("AAPL")
        assert cached == {"trailingPE": 28.5}
        # Defensive copy: mutating the returned dict should not corrupt the cache.
        cached["trailingPE"] = 999.0
        assert c.get("AAPL") == {"trailingPE": 28.5}

    def test_cache_negative_entry(self):
        """An empty-dict response is a valid cache entry (negative caching)."""
        from data.market_data import _FundamentalsCache
        c = _FundamentalsCache(ttl_seconds=60)
        c.put("BAD", {})
        assert c.get("BAD") == {}  # Distinct from None (miss)

    def test_ttl_expiry(self, monkeypatch):
        from data.market_data import _FundamentalsCache
        c = _FundamentalsCache(ttl_seconds=1)
        c.put("AAPL", {"x": 1})
        # Fast-forward by patching time.monotonic.
        import data.market_data as md
        orig = md.time.monotonic()
        monkeypatch.setattr(md.time, "monotonic", lambda: orig + 2.0)
        assert c.get("AAPL") is None


class TestCompositeProviderFundamentalsCache:
    """The composite-level cache prevents the fundamentals provider re-hammering.

    Fundamentals now come from ``YahooFundamentalsProvider`` (primary), not
    a vendor SDK. This test injects a call-counting fake onto the composite's
    ``_fundamentals_provider`` so it stays fully offline (no yfinance network)
    and proves the composite TTL cache deduplicates repeat lookups.
    """

    def test_composite_caches_final_result(self):
        from data.market_data import CompositeProvider
        with patch.multiple(
            "settings.settings",
            MARKET_DATA_PROVIDER=None, FUNDAMENTALS_SOURCE="yahoo",
        ):
            cp = CompositeProvider()
            call_count = {"n": 0}

            class _FakePrimary:
                source_name = "yahoo_computed"

                def get_fundamentals(self, sym):  # noqa: ARG002
                    call_count["n"] += 1
                    return {"trailingPE": 28.5}

            cp._fundamentals_provider = _FakePrimary()

            cp.get_fundamentals("AAPL")
            cp.get_fundamentals("AAPL")
            cp.get_fundamentals("AAPL")

            assert call_count["n"] == 1  # Composite cache deduplicates


# ---------------------------------------------------------------------------
# 11. CompositeProvider config sourced from settings.settings, not os.environ
#     (2026-07 fix -- mirrors the settings-not-os.environ convention
#     and prompt_registry/registry.py's precedent: pydantic-settings'
#     env_file=".env" loading populates settings.settings directly, NOT the
#     real os.environ, so every knob CompositeProvider reads must come from
#     settings.settings.X. Each test below patches settings.settings ONLY
#     (never os.environ) with a value that differs from the hard-coded
#     fallback default, so a regression back to os.environ.get(...) would
#     make the assertion observe the stale default instead and fail.
# ---------------------------------------------------------------------------

class TestCompositeProviderSettingsWiring:
    def _patched(self, **overrides):
        base = dict(
            MARKET_DATA_PROVIDER=None,
            FUNDAMENTALS_SOURCE="yahoo",
        )
        base.update(overrides)
        return patch.multiple("settings.settings", **base)

    def test_quote_ttl_sourced_from_settings(self):
        from data.market_data import CompositeProvider
        with self._patched(MARKET_DATA_QUOTE_TTL_SECONDS=77):
            cp = CompositeProvider()
        assert cp._cache._ttl == 77

    def test_bars_ttl_sourced_from_settings(self):
        from data.market_data import CompositeProvider
        with self._patched(MARKET_DATA_BARS_TTL_SECONDS=123):
            cp = CompositeProvider()
        assert cp._bars_cache._ttl == 123

    def test_bars_ttl_lazy_init_fallback_sourced_from_settings(self):
        """get_intraday_bars' __new__-fixture lazy-init branch must also read
        settings.settings, not just __init__'s primary path."""
        from data.market_data import CompositeProvider, YFinanceProvider
        with self._patched(MARKET_DATA_BARS_TTL_SECONDS=456):
            cp = CompositeProvider.__new__(CompositeProvider)
            cp._quote_provider = MagicMock(spec=YFinanceProvider)
            cp._quote_provider.get_intraday_bars.return_value = pd.DataFrame(
                {"Open": [1.0], "High": [1.0], "Low": [1.0], "Close": [1.0], "Volume": [1]},
                index=pd.DatetimeIndex(["2025-01-01"]),
            )
            cp.get_intraday_bars("AAPL")
        assert cp._bars_cache._ttl == 456

    def test_fundamentals_cache_ttls_sourced_from_settings(self):
        from data.market_data import CompositeProvider
        with self._patched(
            FUNDAMENTALS_CACHE_TTL_SECONDS=5000, FUNDAMENTALS_NEG_CACHE_TTL_SECONDS=50,
        ):
            cp = CompositeProvider()
        assert cp._fundamentals_cache._ttl == 5000
        assert cp._fundamentals_cache._neg_ttl == 50

    def test_fundamentals_cache_ttls_lazy_init_fallback_sourced_from_settings(self):
        """get_fundamentals' __new__-fixture lazy-init branch must also read
        settings.settings, not just __init__'s primary path."""
        from data.market_data import CompositeProvider, YahooFundamentalsProvider
        with self._patched(
            FUNDAMENTALS_CACHE_TTL_SECONDS=6000, FUNDAMENTALS_NEG_CACHE_TTL_SECONDS=60,
        ):
            cp = CompositeProvider.__new__(CompositeProvider)
            cp._quote_provider = MagicMock()
            cp._fundamentals_provider = MagicMock(spec=YahooFundamentalsProvider)
            cp._fundamentals_provider.get_fundamentals.return_value = {"trailingPE": 1.0}
            cp.get_fundamentals("AAPL")
        assert cp._fundamentals_cache._ttl == 6000
        assert cp._fundamentals_cache._neg_ttl == 60

    def test_fundamentals_source_yfinance_info_sourced_from_settings(self):
        from data.market_data import CompositeProvider, YFinanceProvider
        with self._patched(FUNDAMENTALS_SOURCE="yfinance_info"):
            cp = CompositeProvider()
        assert isinstance(cp._fundamentals_provider, YFinanceProvider)

    def test_fundamentals_source_yahoo_sourced_from_settings(self):
        from data.market_data import CompositeProvider, YahooFundamentalsProvider
        with self._patched(FUNDAMENTALS_SOURCE="yahoo"):
            cp = CompositeProvider()
        assert isinstance(cp._fundamentals_provider, YahooFundamentalsProvider)

    def test_beta_lookback_days_sourced_from_settings(self):
        from data.market_data import YahooFundamentalsProvider
        with patch("settings.settings.BETA_LOOKBACK_DAYS", 90):
            assert YahooFundamentalsProvider._beta_period() == "3mo"
        with patch("settings.settings.BETA_LOOKBACK_DAYS", 1260):
            assert YahooFundamentalsProvider._beta_period() == "5y"


# ---------------------------------------------------------------------------
# 12. FMP fundamentals wiring: FUNDAMENTALS_SOURCE=fmp selection + the
#     ordered fallback chain in CompositeProvider.get_fundamentals (wave 1).
#     The pure mapping layer (data/fmp_fundamentals.py) and FMPProvider's own
#     I/O-shell behavior have their own dedicated test files
#     (tests/test_fmp_fundamentals.py, tests/test_fmp_provider.py); this
#     class only covers CompositeProvider's SELECTION and CHAIN logic.
# ---------------------------------------------------------------------------

class TestFMPFundamentalsChain:
    """The single most important invariant here: with FUNDAMENTALS_SOURCE at
    its default, the pre-existing Yahoo -> yfinance chain is BYTE-IDENTICAL
    to before FMP existed, even when FMP_API_KEY is set and FMP is fully
    configured to fail. FMP_API_KEY alone must never elect FMP."""

    @pytest.fixture(autouse=True)
    def _reset_serve_counts(self):
        from data.market_data import reset_provider_serve_counts
        reset_provider_serve_counts()
        yield
        reset_provider_serve_counts()

    def _patched(self, **overrides):
        base = dict(
            MARKET_DATA_PROVIDER=None,
            FMP_API_KEY=None, FUNDAMENTALS_SOURCE="yahoo", FMP_FALLBACK_ENABLED=True,
            # Defaults ON here so every existing "FMP actually serves" test
            # below keeps exercising that path -- FMP_FUNDAMENTALS_ENABLED is
            # the independent capability gate wired in on top of
            # FUNDAMENTALS_SOURCE=fmp (see TestFMPCapabilityGates for
            # coverage of the gate being off).
            FMP_FUNDAMENTALS_ENABLED=True,
        )
        base.update(overrides)
        return patch.multiple("settings.settings", **base)

    # -- 1. Flag-off byte-identical -----------------------------------
    def test_flag_off_fmp_key_set_but_source_not_fmp_selects_yahoo(self):
        """FMP_API_KEY alone must NEVER elect FMP -- FUNDAMENTALS_SOURCE must
        ALSO be explicitly 'fmp' (the two-gate convention)."""
        from data.market_data import CompositeProvider, YahooFundamentalsProvider

        with self._patched(FMP_API_KEY="a-real-looking-key", FUNDAMENTALS_SOURCE="yahoo"):
            cp = CompositeProvider()
        assert isinstance(cp._fundamentals_provider, YahooFundamentalsProvider)

    def test_flag_off_get_fundamentals_never_touches_fmp_network(self):
        from data.market_data import CompositeProvider, YahooFundamentalsProvider

        # The settings patch stays open across BOTH construction and the
        # get_fundamentals() call: FMP_FALLBACK_ENABLED (irrelevant on this
        # branch, but the general pattern below relies on it) and the
        # provider-selection settings are read at different times.
        with self._patched(FMP_API_KEY="a-real-looking-key", FUNDAMENTALS_SOURCE="yahoo"):
            cp = CompositeProvider()
            with patch("data.fmp_client.requests.get") as mock_get, \
                 patch.object(
                     YahooFundamentalsProvider, "get_fundamentals",
                     return_value={"trailingPE": 1.0},
                 ):
                cp.get_fundamentals("AAPL")
            mock_get.assert_not_called()

    # -- 2. FUNDAMENTALS_SOURCE=fmp without a key -> graceful fallback ---
    def test_fmp_source_without_api_key_falls_back_to_yahoo(self, caplog):
        import logging
        from data.market_data import CompositeProvider, FMPProvider
        with self._patched(FUNDAMENTALS_SOURCE="fmp", FMP_API_KEY=None):
            with caplog.at_level(logging.WARNING, logger="data.market_data"):
                cp = CompositeProvider()
        assert not isinstance(cp._fundamentals_provider, FMPProvider)
        assert "falling back to the default fundamentals provider" in caplog.text

    def test_fmp_source_with_blank_api_key_also_falls_back(self, caplog):
        import logging
        from data.market_data import CompositeProvider, FMPProvider
        with self._patched(FUNDAMENTALS_SOURCE="fmp", FMP_API_KEY="   "):
            with caplog.at_level(logging.WARNING, logger="data.market_data"):
                cp = CompositeProvider()
        assert not isinstance(cp._fundamentals_provider, FMPProvider)
        assert "FMP_API_KEY is not set" in caplog.text

    def test_fmp_source_with_key_selects_fmp_provider(self):
        from data.market_data import CompositeProvider, FMPProvider
        with self._patched(FUNDAMENTALS_SOURCE="fmp", FMP_API_KEY="a-real-looking-key"):
            cp = CompositeProvider()
        assert isinstance(cp._fundamentals_provider, FMPProvider)

    # -- 3. FMP empty -> Yahoo serves, tagged, counted, WARNING logged --
    def test_fmp_empty_falls_back_to_yahoo_then_serves_and_counts(self, caplog):
        import logging
        from data.market_data import (
            CompositeProvider,
            FMPProvider,
            YahooFundamentalsProvider,
            get_provider_serve_counts,
        )
        with self._patched(FUNDAMENTALS_SOURCE="fmp", FMP_API_KEY="a-real-looking-key"):
            cp = CompositeProvider()

            yahoo_fund = {"trailingPE": 28.5}
            with patch.object(FMPProvider, "get_fundamentals", return_value={}), \
                 patch.object(YahooFundamentalsProvider, "get_fundamentals", return_value=yahoo_fund), \
                 caplog.at_level(logging.WARNING, logger="data.market_data"):
                out = cp.get_fundamentals("AAPL")

        assert out["_source"] == "yahoo_computed"
        assert out["trailingPE"] == 28.5
        assert any(
            r.levelno == logging.WARNING and "returned nothing for AAPL" in r.message
            for r in caplog.records
        )
        assert get_provider_serve_counts()[("fundamentals", "yahoo_computed")] == 1

    # -- 4. All three chain members empty -> {} cached at negative TTL --
    def test_all_three_chain_members_empty_returns_empty_and_caches_negative(self):
        from data.market_data import (
            CompositeProvider,
            FMPProvider,
            YahooFundamentalsProvider,
            YFinanceProvider,
        )
        with self._patched(FUNDAMENTALS_SOURCE="fmp", FMP_API_KEY="a-real-looking-key"):
            cp = CompositeProvider()

            with patch.object(FMPProvider, "get_fundamentals", return_value={}), \
                 patch.object(YahooFundamentalsProvider, "get_fundamentals", return_value={}), \
                 patch.object(YFinanceProvider, "get_fundamentals", return_value={}):
                out = cp.get_fundamentals("AAPL")
            assert out == {}

            # Cached at the negative TTL -- a second call hits the cache,
            # never re-consulting any chain member.
            with patch.object(FMPProvider, "get_fundamentals", return_value={}) as fmp_mock, \
                 patch.object(YahooFundamentalsProvider, "get_fundamentals", return_value={}) as yahoo_mock, \
                 patch.object(YFinanceProvider, "get_fundamentals", return_value={}) as yf_mock:
                cp.get_fundamentals("AAPL")
            fmp_mock.assert_not_called()
            yahoo_mock.assert_not_called()
            yf_mock.assert_not_called()

    # -- 5. FMP_FALLBACK_ENABLED=False -> chain length 1 ----------------
    def test_fallback_disabled_chain_is_fmp_only(self):
        from data.market_data import CompositeProvider, FMPProvider, YahooFundamentalsProvider
        with self._patched(
            FUNDAMENTALS_SOURCE="fmp", FMP_API_KEY="a-real-looking-key",
            FMP_FALLBACK_ENABLED=False,
        ):
            cp = CompositeProvider()

            with patch.object(FMPProvider, "get_fundamentals", return_value={}), \
                 patch.object(
                     YahooFundamentalsProvider, "get_fundamentals",
                     return_value={"trailingPE": 1.0},
                 ) as yahoo_mock:
                out = cp.get_fundamentals("AAPL")

            assert out == {}
            yahoo_mock.assert_not_called()

    def test_fallback_disabled_but_fmp_succeeds_still_serves_and_tags(self):
        from data.market_data import CompositeProvider, FMPProvider
        with self._patched(
            FUNDAMENTALS_SOURCE="fmp", FMP_API_KEY="a-real-looking-key",
            FMP_FALLBACK_ENABLED=False,
        ):
            cp = CompositeProvider()

            with patch.object(FMPProvider, "get_fundamentals", return_value={"trailingPE": 9.0}):
                out = cp.get_fundamentals("AAPL")
            assert out["trailingPE"] == 9.0
            assert out["_source"] == "fmp"

    # -- 6. Existing Yahoo -> yfinance chain completely untouched -------
    def test_default_config_chain_untouched_even_with_fmp_fully_configured(self):
        """Regression guard: even with FMP fully configured (a real-looking
        key present) but FUNDAMENTALS_SOURCE left at its default, the
        existing 2-element Yahoo -> yfinance chain must be exactly what it
        is today -- FMP must never appear in it, and no FMP network call is
        ever attempted."""
        from data.market_data import CompositeProvider, YahooFundamentalsProvider, YFinanceProvider

        with self._patched(FMP_API_KEY="a-real-looking-key", FUNDAMENTALS_SOURCE="yahoo"):
            cp = CompositeProvider()

            with patch.object(YahooFundamentalsProvider, "get_fundamentals", return_value={}), \
                 patch.object(
                     YFinanceProvider, "get_fundamentals",
                     return_value={"trailingPE": 2.0},
                 ) as yf_mock, \
                 patch("data.fmp_client.requests.get") as fmp_get_mock:
                out = cp.get_fundamentals("AAPL")

            assert out == {"trailingPE": 2.0}
            yf_mock.assert_called_once()
            fmp_get_mock.assert_not_called()
            # No "_source" tagging on the legacy path -- the returned dict is
            # exactly what YFinanceProvider.get_fundamentals returned, byte
            # for byte (existing tests pin this same no-extra-keys contract).
            assert "_source" not in out

    def test_default_config_yfinance_info_source_also_untouched(self):
        """The other pre-existing non-FMP branch (FUNDAMENTALS_SOURCE=
        yfinance_info) must be equally unaffected by FMP's existence."""
        from data.market_data import CompositeProvider, YFinanceProvider

        with self._patched(FMP_API_KEY="a-real-looking-key", FUNDAMENTALS_SOURCE="yfinance_info"):
            cp = CompositeProvider()
            assert isinstance(cp._fundamentals_provider, YFinanceProvider)

            with patch.object(
                YFinanceProvider, "get_fundamentals", return_value={"trailingPE": 3.0},
            ), patch("data.fmp_client.requests.get") as fmp_get_mock:
                out = cp.get_fundamentals("AAPL")
            assert out == {"trailingPE": 3.0}
            fmp_get_mock.assert_not_called()


# ---------------------------------------------------------------------------
# 10. FMP quote/bars fallback chain (wave 2).
# ---------------------------------------------------------------------------

class TestFMPQuoteBarsChain:
    """The single most important invariant here: with MARKET_DATA_PROVIDER at
    its default, the pre-existing yfinance quote/bars path is
    BYTE-IDENTICAL to before FMP existed, even when FMP_API_KEY is set and
    FMP is fully configured to fail. FMP_API_KEY alone must never elect FMP.
    Mirrors ``TestFMPFundamentalsChain``'s structure exactly, one level up
    the stack (quotes/bars instead of fundamentals)."""

    @pytest.fixture(autouse=True)
    def _reset_serve_counts(self):
        from data.market_data import reset_provider_serve_counts
        reset_provider_serve_counts()
        yield
        reset_provider_serve_counts()

    def _patched(self, **overrides):
        base = dict(
            MARKET_DATA_PROVIDER=None,
            FMP_API_KEY=None, FUNDAMENTALS_SOURCE="yahoo", FMP_FALLBACK_ENABLED=True,
            # Defaults ON here so every existing "FMP actually serves" test
            # below keeps exercising that path -- FMP_QUOTES_ENABLED /
            # FMP_BARS_ENABLED are the independent capability gates wired in
            # on top of MARKET_DATA_PROVIDER=fmp (see
            # TestFMPCapabilityGates for coverage of each gate being off,
            # including independently of one another).
            FMP_QUOTES_ENABLED=True, FMP_BARS_ENABLED=True,
        )
        base.update(overrides)
        return patch.multiple("settings.settings", **base)

    # -- 1. Flag-off byte-identical -------------------------------------
    def test_flag_off_fmp_key_set_but_provider_not_fmp_selects_yfinance(self):
        """FMP_API_KEY alone must NEVER elect FMP -- MARKET_DATA_PROVIDER
        must ALSO be explicitly 'fmp' (the two-gate convention)."""
        from data.market_data import CompositeProvider, YFinanceProvider
        with self._patched(FMP_API_KEY="a-real-looking-key", MARKET_DATA_PROVIDER=None):
            cp = CompositeProvider()
        assert isinstance(cp._quote_provider, YFinanceProvider)

    def test_flag_off_never_touches_fmp_network(self):
        from data.market_data import CompositeProvider, YFinanceProvider
        with self._patched(FMP_API_KEY="a-real-looking-key", MARKET_DATA_PROVIDER=None):
            cp = CompositeProvider()
            with patch("data.fmp_client.requests.get") as mock_get, \
                 patch.object(
                     YFinanceProvider, "get_latest_quote",
                     return_value=_make_fake_quote("AAPL", "yfinance"),
                 ), \
                 patch.object(
                     YFinanceProvider, "get_intraday_bars",
                     return_value=_make_fake_bars_df(),
                 ):
                cp.get_latest_quote("AAPL")
                cp.get_intraday_bars("AAPL")
            mock_get.assert_not_called()

    # -- 2. MARKET_DATA_PROVIDER=fmp without a key -> graceful fallback --
    def test_fmp_provider_without_api_key_falls_back_to_default(self, caplog):
        import logging
        from data.market_data import CompositeProvider, FMPProvider
        with self._patched(MARKET_DATA_PROVIDER="fmp", FMP_API_KEY=None):
            with caplog.at_level(logging.WARNING, logger="data.market_data"):
                cp = CompositeProvider()
        assert not isinstance(cp._quote_provider, FMPProvider)
        assert "falling back to the default quote/bars provider" in caplog.text

    def test_fmp_provider_with_blank_api_key_also_falls_back(self, caplog):
        import logging
        from data.market_data import CompositeProvider, FMPProvider
        with self._patched(MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="   "):
            with caplog.at_level(logging.WARNING, logger="data.market_data"):
                cp = CompositeProvider()
        assert not isinstance(cp._quote_provider, FMPProvider)
        assert "FMP_API_KEY is not set" in caplog.text

    def test_fmp_provider_with_key_selects_fmp_provider(self):
        from data.market_data import CompositeProvider, FMPProvider
        with self._patched(MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key"):
            cp = CompositeProvider()
        assert isinstance(cp._quote_provider, FMPProvider)

    def test_fmp_selection_logs_info_reminder_about_verify_script(self, caplog):
        """Deliverable 5: an INFO startup line naming the active
        FMP_BARS_ADJUSTMENT variant and a reminder that
        scripts/verify_fmp_bars.py should have been run and passed."""
        import logging
        from data.market_data import CompositeProvider
        with self._patched(MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key"), \
             caplog.at_level(logging.INFO, logger="data.market_data"):
            CompositeProvider()
        assert any(
            "verify_fmp_bars.py" in r.message and "FMP_BARS_ADJUSTMENT" in r.message
            for r in caplog.records
        )

    # -- 3. FMP quote/bars raise -> yfinance serves, counted, WARNING ----
    def test_fmp_quote_failure_falls_back_to_yfinance_then_serves_and_counts(self, caplog):
        import logging
        from data.market_data import (
            CompositeProvider, FMPProvider, YFinanceProvider,
            MarketDataError, get_provider_serve_counts,
        )
        with self._patched(MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key"):
            cp = CompositeProvider()

            yf_quote = _make_fake_quote("AAPL", "yfinance")
            with patch.object(
                     FMPProvider, "get_latest_quote",
                     side_effect=MarketDataError("FMP down"),
                 ), \
                 patch.object(YFinanceProvider, "get_latest_quote", return_value=yf_quote), \
                 caplog.at_level(logging.WARNING, logger="data.market_data"):
                out = cp.get_latest_quote("AAPL")

        assert out.source == "yfinance"
        assert any(
            r.levelno == logging.WARNING and "trying next in chain" in r.message
            for r in caplog.records
        )
        assert get_provider_serve_counts()[("quote", "yfinance")] == 1

    def test_fmp_bars_failure_falls_back_to_yfinance_then_serves_and_counts(self, caplog):
        import logging
        from data.market_data import (
            CompositeProvider, FMPProvider, YFinanceProvider,
            MarketDataError, get_provider_serve_counts,
        )
        with self._patched(MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key"):
            cp = CompositeProvider()

            yf_bars = _make_fake_bars_df()
            with patch.object(
                     FMPProvider, "get_intraday_bars",
                     side_effect=MarketDataError("FMP down"),
                 ), \
                 patch.object(YFinanceProvider, "get_intraday_bars", return_value=yf_bars), \
                 caplog.at_level(logging.WARNING, logger="data.market_data"):
                out = cp.get_intraday_bars("AAPL")

        pd.testing.assert_frame_equal(out, yf_bars)
        assert any(
            r.levelno == logging.WARNING and "trying next in chain" in r.message
            for r in caplog.records
        )
        assert get_provider_serve_counts()[("bars", "yfinance")] == 1

    # -- 4. FMP_FALLBACK_ENABLED=False -> chain length 1 -----------------
    def test_fallback_disabled_quote_chain_is_fmp_only(self):
        from data.market_data import (
            CompositeProvider, FMPProvider, YFinanceProvider, MarketDataError,
        )
        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
            FMP_FALLBACK_ENABLED=False,
        ):
            cp = CompositeProvider()
            with patch.object(
                     FMPProvider, "get_latest_quote",
                     side_effect=MarketDataError("FMP down"),
                 ), \
                 patch.object(YFinanceProvider, "get_latest_quote") as yf_mock:
                with pytest.raises(MarketDataError):
                    cp.get_latest_quote("AAPL")
            yf_mock.assert_not_called()

    def test_fallback_disabled_bars_chain_is_fmp_only(self):
        from data.market_data import (
            CompositeProvider, FMPProvider, YFinanceProvider, MarketDataError,
        )
        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
            FMP_FALLBACK_ENABLED=False,
        ):
            cp = CompositeProvider()
            with patch.object(
                     FMPProvider, "get_intraday_bars",
                     side_effect=MarketDataError("FMP down"),
                 ), \
                 patch.object(YFinanceProvider, "get_intraday_bars") as yf_mock:
                with pytest.raises(MarketDataError):
                    cp.get_intraday_bars("AAPL")
            yf_mock.assert_not_called()

    def test_fallback_disabled_but_fmp_succeeds_still_serves(self):
        from data.market_data import CompositeProvider, FMPProvider
        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
            FMP_FALLBACK_ENABLED=False,
        ):
            cp = CompositeProvider()
            fmp_quote = _make_fake_quote("AAPL", "fmp")
            with patch.object(FMPProvider, "get_latest_quote", return_value=fmp_quote):
                out = cp.get_latest_quote("AAPL")
            assert out.source == "fmp"

    # -- 5. Cache-then-chain ordering -------------------------------------
    def test_cached_quote_never_triggers_chain(self):
        from data.market_data import CompositeProvider, FMPProvider, YFinanceProvider
        with self._patched(MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key"):
            cp = CompositeProvider()
            fmp_quote = _make_fake_quote("AAPL", "fmp")
            with patch.object(FMPProvider, "get_latest_quote", return_value=fmp_quote) as fmp_mock:
                cp.get_latest_quote("AAPL")  # populates the cache
            assert fmp_mock.call_count == 1

            with patch.object(FMPProvider, "get_latest_quote") as fmp_mock2, \
                 patch.object(YFinanceProvider, "get_latest_quote") as yf_mock2:
                cp.get_latest_quote("AAPL")  # must be served from cache
            fmp_mock2.assert_not_called()
            yf_mock2.assert_not_called()

    def test_cached_bars_never_trigger_chain(self):
        from data.market_data import CompositeProvider, FMPProvider, YFinanceProvider
        with self._patched(MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key"):
            cp = CompositeProvider()
            fmp_bars = _make_fake_bars_df()
            with patch.object(FMPProvider, "get_intraday_bars", return_value=fmp_bars) as fmp_mock:
                cp.get_intraday_bars("AAPL", lookback_days=50)  # populates the cache
            assert fmp_mock.call_count == 1

            with patch.object(FMPProvider, "get_intraday_bars") as fmp_mock2, \
                 patch.object(YFinanceProvider, "get_intraday_bars") as yf_mock2:
                cp.get_intraday_bars("AAPL", lookback_days=50)  # must be served from cache
            fmp_mock2.assert_not_called()
            yf_mock2.assert_not_called()

    # -- 6. Existing yfinance quote/bars path completely untouched --
    def test_default_config_quote_path_untouched_even_with_fmp_fully_configured(self):
        """Regression guard: even with FMP fully configured (a real-looking
        key present) but MARKET_DATA_PROVIDER left at its default, the
        existing single-provider quote path must be exactly what it is
        today -- no chain, no FMP network call ever attempted."""
        from data.market_data import CompositeProvider, YFinanceProvider

        with self._patched(FMP_API_KEY="a-real-looking-key", MARKET_DATA_PROVIDER=None):
            cp = CompositeProvider()
            yf_quote = _make_fake_quote("AAPL", "yfinance")
            with patch.object(
                     YFinanceProvider, "get_latest_quote", return_value=yf_quote,
                 ) as yf_mock, \
                 patch("data.fmp_client.requests.get") as fmp_get_mock:
                out = cp.get_latest_quote("AAPL")

            assert out.source == "yfinance"
            yf_mock.assert_called_once()
            fmp_get_mock.assert_not_called()

    def test_default_config_bars_path_untouched_even_with_fmp_fully_configured(self):
        from data.market_data import CompositeProvider, YFinanceProvider

        with self._patched(FMP_API_KEY="a-real-looking-key", MARKET_DATA_PROVIDER=None):
            cp = CompositeProvider()
            yf_bars = _make_fake_bars_df()
            with patch.object(
                     YFinanceProvider, "get_intraday_bars", return_value=yf_bars,
                 ) as yf_mock, \
                 patch("data.fmp_client.requests.get") as fmp_get_mock:
                out = cp.get_intraday_bars("AAPL")

            pd.testing.assert_frame_equal(out, yf_bars)
            yf_mock.assert_called_once()
            fmp_get_mock.assert_not_called()


# ---------------------------------------------------------------------------
# 11. FMP_QUOTES_ENABLED / FMP_BARS_ENABLED / FMP_FUNDAMENTALS_ENABLED --
# the independent per-capability gates on top of MARKET_DATA_PROVIDER=fmp /
# FUNDAMENTALS_SOURCE=fmp. These were originally shipped as reserved,
# unread settings (documented as a "two-gate convention" that the code never
# actually enforced); this class covers the follow-up that wires them in for
# real. The defining property under test throughout: MARKET_DATA_PROVIDER=fmp
# selects the FMPProvider OBJECT, but each capability (quotes, bars,
# fundamentals) independently decides whether that object actually SERVES --
# a gate being off must behave EXACTLY like MARKET_DATA_PROVIDER/
# FUNDAMENTALS_SOURCE had never selected 'fmp' at all for that capability,
# unconditionally (i.e. NOT governed by FMP_FALLBACK_ENABLED, since FMP was
# never attempted in the first place -- there's nothing to "fall back" from).
# ---------------------------------------------------------------------------

class TestFMPCapabilityGates:
    @pytest.fixture(autouse=True)
    def _reset_serve_counts(self):
        from data.market_data import reset_provider_serve_counts
        reset_provider_serve_counts()
        yield
        reset_provider_serve_counts()

    def _patched(self, **overrides):
        base = dict(
            MARKET_DATA_PROVIDER=None,
            FMP_API_KEY=None, FUNDAMENTALS_SOURCE="yahoo", FMP_FALLBACK_ENABLED=True,
            FMP_QUOTES_ENABLED=False, FMP_BARS_ENABLED=False, FMP_FUNDAMENTALS_ENABLED=False,
        )
        base.update(overrides)
        return patch.multiple("settings.settings", **base)

    # -- Quotes gate, independently -------------------------------------
    def test_quotes_gate_off_falls_through_to_default_unconditionally(self):
        """MARKET_DATA_PROVIDER=fmp + FMP_QUOTES_ENABLED=False: quotes must
        be served by the plain yfinance default, with
        ZERO FMP network activity -- even though FMP_FALLBACK_ENABLED is at
        its default True, this is NOT a fallback (FMP was never attempted)."""
        from data.market_data import CompositeProvider, YFinanceProvider

        with self._patched(MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key"):
            cp = CompositeProvider()
            yf_quote = _make_fake_quote("AAPL", "yfinance")
            with patch.object(
                     YFinanceProvider, "get_latest_quote", return_value=yf_quote,
                 ) as yf_mock, \
                 patch("data.fmp_client.requests.get") as fmp_get_mock:
                out = cp.get_latest_quote("AAPL")

            assert out.source == "yfinance"
            yf_mock.assert_called_once()
            fmp_get_mock.assert_not_called()

    def test_quotes_gate_off_even_with_fallback_disabled_still_serves(self):
        """The capability-gate-off path must NOT be short-circuited by
        FMP_FALLBACK_ENABLED=False -- that setting only governs what happens
        after a REAL FMP attempt fails, and FMP is never attempted here."""
        from data.market_data import CompositeProvider, YFinanceProvider

        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
            FMP_FALLBACK_ENABLED=False,
        ):
            cp = CompositeProvider()
            yf_quote = _make_fake_quote("AAPL", "yfinance")
            with patch.object(YFinanceProvider, "get_latest_quote", return_value=yf_quote):
                out = cp.get_latest_quote("AAPL")
            assert out.source == "yfinance"

    def test_quotes_gate_on_bars_gate_off_are_independent(self):
        """The whole point of two separate settings: quotes can use FMP while
        bars fall through to the default, from the SAME CompositeProvider
        instance, without touching MARKET_DATA_PROVIDER at all."""
        from data.market_data import CompositeProvider, FMPProvider, YFinanceProvider

        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
            FMP_QUOTES_ENABLED=True, FMP_BARS_ENABLED=False,
        ):
            cp = CompositeProvider()
            fmp_quote = _make_fake_quote("AAPL", "fmp")
            yf_bars = _make_fake_bars_df()
            with patch.object(FMPProvider, "get_latest_quote", return_value=fmp_quote), \
                 patch.object(FMPProvider, "get_intraday_bars") as fmp_bars_mock, \
                 patch.object(YFinanceProvider, "get_intraday_bars", return_value=yf_bars):
                quote_out = cp.get_latest_quote("AAPL")
                bars_out = cp.get_intraday_bars("AAPL")

            assert quote_out.source == "fmp"
            pd.testing.assert_frame_equal(bars_out, yf_bars)
            fmp_bars_mock.assert_not_called()

    # -- Bars gate, independently ----------------------------------------
    def test_bars_gate_off_falls_through_to_default_unconditionally(self):
        from data.market_data import CompositeProvider, YFinanceProvider

        with self._patched(MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key"):
            cp = CompositeProvider()
            yf_bars = _make_fake_bars_df()
            with patch.object(
                     YFinanceProvider, "get_intraday_bars", return_value=yf_bars,
                 ) as yf_mock, \
                 patch("data.fmp_client.requests.get") as fmp_get_mock:
                out = cp.get_intraday_bars("AAPL")

            pd.testing.assert_frame_equal(out, yf_bars)
            yf_mock.assert_called_once()
            fmp_get_mock.assert_not_called()

    def test_bars_gate_on_quotes_gate_off_are_independent(self):
        """The mirror image of test_quotes_gate_on_bars_gate_off_are_independent."""
        from data.market_data import CompositeProvider, FMPProvider, YFinanceProvider

        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
            FMP_QUOTES_ENABLED=False, FMP_BARS_ENABLED=True,
        ):
            cp = CompositeProvider()
            fmp_bars = _make_fake_bars_df()
            yf_quote = _make_fake_quote("AAPL", "yfinance")
            with patch.object(FMPProvider, "get_intraday_bars", return_value=fmp_bars), \
                 patch.object(FMPProvider, "get_latest_quote") as fmp_quote_mock, \
                 patch.object(YFinanceProvider, "get_latest_quote", return_value=yf_quote):
                bars_out = cp.get_intraday_bars("AAPL")
                quote_out = cp.get_latest_quote("AAPL")

            pd.testing.assert_frame_equal(bars_out, fmp_bars)
            assert quote_out.source == "yfinance"
            fmp_quote_mock.assert_not_called()

    # -- Fundamentals gate, independently ---------------------------------
    def test_fundamentals_gate_off_falls_through_to_default_unconditionally(self):
        from data.market_data import CompositeProvider, YahooFundamentalsProvider

        with self._patched(FUNDAMENTALS_SOURCE="fmp", FMP_API_KEY="a-real-looking-key"):
            cp = CompositeProvider()
            with patch.object(
                     YahooFundamentalsProvider, "get_fundamentals",
                     return_value={"trailingPE": 12.0},
                 ) as yahoo_mock, \
                 patch("data.fmp_client.requests.get") as fmp_get_mock:
                out = cp.get_fundamentals("AAPL")

            assert out == {"trailingPE": 12.0}
            yahoo_mock.assert_called_once()
            fmp_get_mock.assert_not_called()
            # No "_source" tagging on the legacy path this falls through to
            # -- matches TestFMPFundamentalsChain's default-config contract.
            assert "_source" not in out

    def test_fundamentals_gate_off_even_with_fallback_disabled_still_serves(self):
        from data.market_data import CompositeProvider, YahooFundamentalsProvider

        with self._patched(
            FUNDAMENTALS_SOURCE="fmp", FMP_API_KEY="a-real-looking-key",
            FMP_FALLBACK_ENABLED=False,
        ):
            cp = CompositeProvider()
            with patch.object(
                YahooFundamentalsProvider, "get_fundamentals",
                return_value={"trailingPE": 12.0},
            ):
                out = cp.get_fundamentals("AAPL")
            assert out == {"trailingPE": 12.0}

    # -- Observability: is_realtime / quote_source / source_name must be
    #    honest about the EFFECTIVE provider, not the merely-selected one --
    def test_quote_source_and_is_realtime_reflect_effective_not_selected_provider(self):
        from data.market_data import CompositeProvider

        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
            FMP_QUOTES_ENABLED=False, FMP_QUOTES_REALTIME=True,
        ):
            cp = CompositeProvider()
            # Provider SELECTION still picked FMP...
            from data.market_data import FMPProvider
            assert isinstance(cp._quote_provider, FMPProvider)
            # ...but with the capability gate off, the observable labels must
            # report the provider that ACTUALLY serves quotes (yfinance),
            # never "fmp" -- even though FMP_QUOTES_REALTIME=True would have
            # made is_realtime True had FMP genuinely been serving.
            assert cp.quote_source == "yfinance"
            assert cp.is_realtime is False

    def test_source_name_reflects_effective_not_selected_fundamentals_provider(self):
        from data.market_data import CompositeProvider, FMPProvider

        with self._patched(FUNDAMENTALS_SOURCE="fmp", FMP_API_KEY="a-real-looking-key"):
            cp = CompositeProvider()
            assert isinstance(cp._fundamentals_provider, FMPProvider)
            assert cp.source_name != "fmp"


# ---------------------------------------------------------------------------
# 12. CompositeProvider against the genuinely UNTOUCHED Settings() defaults --
# closes a real gap in the FMP test coverage above. Every TestFMP*Chain /
# TestCompositeProviderSelection test above explicitly monkeypatches
# MARKET_DATA_PROVIDER / FUNDAMENTALS_SOURCE (several even hardcode the
# PRE-FMP baseline, MARKET_DATA_PROVIDER=None / FUNDAMENTALS_SOURCE="yahoo",
# as their own "default" fixture -- see TestFMPFundamentalsChain._patched /
# TestFMPQuoteBarsChain._patched) -- none of them ever construct a
# CompositeProvider() against whatever settings.settings ACTUALLY holds at
# that point, which today is MARKET_DATA_PROVIDER="fmp" /
# FUNDAMENTALS_SOURCE="fmp" (settings.py, changed by explicit operator
# decision from the pre-FMP baseline every test above still hardcodes as its
# "default"). A regression that broke the INTERACTION between these
# individually-correct field defaults (e.g. a typo in the string compared
# against MARKET_DATA_PROVIDER, or a refactor of the branch that reads it)
# could pass every test above while the real, unpatched default silently
# fell back to yfinance -- and nothing in the suite would catch it.
# ---------------------------------------------------------------------------

class TestCompositeProviderGenuineDefaultRouting:
    """Constructs ``CompositeProvider()`` against the real, un-monkeypatched
    ``settings.settings`` singleton (conftest.py's autouse reset fixtures
    restore it to the true coded defaults before every test -- see
    ``conftest.py::_clean_settings_between_tests`` / the module-level reset
    at the top of that file) and proves the platform's actual shipped
    defaults route quotes, bars, AND fundamentals to FMP -- not merely that
    a hand-patched ``MARKET_DATA_PROVIDER="fmp"`` would.

    No test here ever monkeypatches ``MARKET_DATA_PROVIDER`` /
    ``FUNDAMENTALS_SOURCE`` / any ``FMP_*_ENABLED`` flag. The only setting
    ever touched is ``FMP_API_KEY`` (via the plain ``monkeypatch`` fixture,
    never ``patch.multiple``, since it is the one field genuinely being
    varied) -- everything else is whatever the untouched singleton holds.
    """

    @pytest.fixture(autouse=True)
    def _reset_serve_counts(self):
        from data.market_data import reset_provider_serve_counts
        reset_provider_serve_counts()
        yield
        reset_provider_serve_counts()

    @staticmethod
    def _fmp_response(payload: Any) -> MagicMock:
        """A minimal stand-in for ``requests.Response`` shaped like
        ``tests/test_fmp_client.py``'s own ``_resp()`` helper (status 200, no
        Retry-After header, ``.json()`` returns ``payload``)."""
        resp = MagicMock()
        resp.status_code = 200
        resp.headers = {}
        resp.json.return_value = payload
        return resp

    # -- 0. Self-check: pin the values every test below assumes against the
    #    REAL settings.py field declarations, so a future intentional
    #    default change fails loudly here instead of this class silently
    #    continuing to test stale assumptions (do not hand-edit these
    #    literals without first re-reading settings.py). ------------------
    def test_documented_defaults_match_settings_py_field_declarations(self):
        from settings import Settings

        assert Settings.model_fields["MARKET_DATA_PROVIDER"].default == "fmp"
        assert Settings.model_fields["FUNDAMENTALS_SOURCE"].default == "fmp"
        assert Settings.model_fields["FMP_QUOTES_ENABLED"].default is True
        assert Settings.model_fields["FMP_BARS_ENABLED"].default is True
        assert Settings.model_fields["FMP_FUNDAMENTALS_ENABLED"].default is True

    def test_settings_singleton_currently_holds_the_real_untouched_defaults(self):
        """Guards the premise every other test in this class relies on: the
        live ``settings.settings`` singleton, at THIS point in the test run
        (no patch applied by this test), actually holds the same values
        pinned above -- not a leftover mutation from a prior test, and not a
        real operator ``.env`` override (this checkout ships none)."""
        from settings import settings as _settings

        assert _settings.MARKET_DATA_PROVIDER == "fmp"
        assert _settings.FUNDAMENTALS_SOURCE == "fmp"
        assert _settings.FMP_QUOTES_ENABLED is True
        assert _settings.FMP_BARS_ENABLED is True
        assert _settings.FMP_FUNDAMENTALS_ENABLED is True
        assert not _settings.FMP_API_KEY  # genuinely absent, not merely falsy-by-luck

    # -- 1. Quotes ---------------------------------------------------------
    def test_quote_path_routes_to_fmp_at_genuine_defaults(self, monkeypatch):
        """With FMP_API_KEY set and every other setting left untouched, the
        quote path must select FMPProvider AND actually invoke the FMP HTTP
        layer -- asserting the mock was called is the only way to prove FMP
        was really the path taken, rather than merely that a Quote came back
        (which the yfinance fallback would also produce)."""
        from settings import settings as _settings
        from data.market_data import (
            CompositeProvider, FMPProvider, get_provider_serve_counts,
        )

        monkeypatch.setattr(_settings, "FMP_API_KEY", "a-real-looking-key")
        cp = CompositeProvider()
        assert isinstance(cp._quote_provider, FMPProvider)

        row = {"symbol": "AAPL", "price": 187.43, "timestamp": _NOW_TS}
        with patch(
            "data.fmp_client.requests.get", return_value=self._fmp_response([row]),
        ) as mock_get:
            out = cp.get_latest_quote("AAPL")

        mock_get.assert_called()
        assert out.source == "fmp"
        assert out.symbol == "AAPL"
        assert out.price == 187.43
        assert get_provider_serve_counts()[("quote", "fmp")] == 1

    # -- 2. Bars -------------------------------------------------------------
    def test_bars_path_routes_to_fmp_at_genuine_defaults(self, monkeypatch):
        from settings import settings as _settings
        from data.market_data import (
            CompositeProvider, FMPProvider, get_provider_serve_counts,
        )

        monkeypatch.setattr(_settings, "FMP_API_KEY", "a-real-looking-key")
        # Pin the bar store's clock seam to the day after the fixture's last
        # bar, so the FMP chain's frozen-frame check sees a FRESH frame and
        # never reaches the real yfinance fallback.
        import data.historical_store as _hs
        from datetime import datetime as _dt
        monkeypatch.setattr(
            _hs, "_now_et", lambda: _dt(2026, 8, 6, 17, 0, tzinfo=_hs._SENTIMENT_ET)
        )
        cp = CompositeProvider()
        assert isinstance(cp._quote_provider, FMPProvider)  # bars share quote selection

        bar_rows = [
            {
                "date": f"2026-08-0{d}", "adjOpen": 100.0 + d, "adjHigh": 101.0 + d,
                "adjLow": 99.0 + d, "adjClose": 100.5 + d, "volume": 1_000_000,
            }
            for d in range(1, 6)
        ]
        with patch(
            "data.fmp_client.requests.get", return_value=self._fmp_response(bar_rows),
        ) as mock_get:
            out = cp.get_intraday_bars("AAPL")

        mock_get.assert_called()
        assert list(out.columns) == ["Open", "High", "Low", "Close", "Volume"]
        assert not out.empty
        assert get_provider_serve_counts()[("bars", "fmp")] == 1

    # -- 3. Fundamentals -----------------------------------------------------
    def test_fundamentals_path_routes_to_fmp_at_genuine_defaults(self, monkeypatch):
        from settings import settings as _settings
        from data.market_data import (
            CompositeProvider, FMPProvider, get_provider_serve_counts,
        )

        monkeypatch.setattr(_settings, "FMP_API_KEY", "a-real-looking-key")
        cp = CompositeProvider()
        assert isinstance(cp._fundamentals_provider, FMPProvider)

        # One row reused across every FMP endpoint FMPProvider.get_fundamentals
        # fans out to (quote/profile/key_metrics_ttm/ratios_ttm/
        # income_statement_ttm/dividends/shares_float, plus two historical_eod
        # calls for the beta computation) -- map_fundamentals degrades any
        # field a given endpoint doesn't actually carry to NaN rather than
        # raising, so a single shared shape is sufficient here; the exact
        # per-field mapping math is already covered by
        # tests/test_fmp_fundamentals.py.
        row = {
            "symbol": "AAPL", "price": 187.43, "companyName": "Apple Fake Co", "timestamp": _NOW_TS,
            "sector": "Technology", "date": "2026-08-01",
            "adjOpen": 185.0, "adjHigh": 188.0, "adjLow": 184.5, "adjClose": 187.0,
            "volume": 50_000_000, "dividend": 0.24,
        }
        with patch(
            "data.fmp_client.requests.get", return_value=self._fmp_response([row]),
        ) as mock_get:
            out = cp.get_fundamentals("AAPL")

        mock_get.assert_called()
        assert out["_source"] == "fmp"
        assert out["shortName"] == "Apple Fake Co"
        assert get_provider_serve_counts()[("fundamentals", "fmp")] == 1

    # -- 4. Negative case: operator forgot to set the key --------------------
    def test_missing_api_key_at_genuine_defaults_falls_back_gracefully(self, caplog):
        """The documented graceful-degrade path, exercised at the platform's
        REAL default (MARKET_DATA_PROVIDER=FUNDAMENTALS_SOURCE="fmp") rather
        than a hand-patched one -- proves the "operator forgot to configure
        FMP_API_KEY" case degrades to the yfinance/Yahoo default with
        a WARNING instead of raising, on a completely untouched singleton."""
        import logging
        from settings import settings as _settings
        from data.market_data import (
            CompositeProvider, FMPProvider, YFinanceProvider, YahooFundamentalsProvider,
        )

        assert not _settings.FMP_API_KEY  # genuinely absent -- never overridden
        assert _settings.MARKET_DATA_PROVIDER == "fmp"
        assert _settings.FUNDAMENTALS_SOURCE == "fmp"

        with caplog.at_level(logging.WARNING, logger="data.market_data"):
            cp = CompositeProvider()  # zero patches of any kind

        # Quote/bars: falls through to the plain yfinance default rather
        # than raising.
        assert not isinstance(cp._quote_provider, FMPProvider)
        assert isinstance(cp._quote_provider, YFinanceProvider)
        assert "falling back to the default quote/bars provider" in caplog.text

        # Fundamentals: the same graceful degrade, independently gated.
        assert not isinstance(cp._fundamentals_provider, FMPProvider)
        assert isinstance(cp._fundamentals_provider, YahooFundamentalsProvider)
        assert "falling back to the default fundamentals provider" in caplog.text

        # And it must not have raised at all -- get_latest_quote should still
        # work end-to-end via the fallback, never a MarketDataError bubbling
        # up just because the operator forgot FMP_API_KEY.
        yf_quote = _make_fake_quote("AAPL", "yfinance")
        with patch.object(YFinanceProvider, "get_latest_quote", return_value=yf_quote), \
             patch("data.fmp_client.requests.get") as fmp_get_mock:
            out = cp.get_latest_quote("AAPL")
        assert out.source == "yfinance"
        fmp_get_mock.assert_not_called()


# ---------------------------------------------------------------------------
# get_quotes_batch -- F6, docs/module_efficiency_redundancy_audit.md
# ---------------------------------------------------------------------------


class TestMarketDataProviderGetQuotesBatchDefault:
    """The ABC's default per-symbol-loop implementation -- exercised via
    YFinanceProvider (which does not override get_quotes_batch), proving
    every non-FMP provider gets correct (if unbatched) behavior for free."""

    def test_resolves_every_symbol_via_get_latest_quote(self, monkeypatch):
        from data.market_data import YFinanceProvider

        provider = YFinanceProvider()
        calls = []

        def _fake_get_latest_quote(self, symbol):
            calls.append(symbol)
            return _make_fake_quote(symbol.upper(), "yfinance")

        monkeypatch.setattr(YFinanceProvider, "get_latest_quote", _fake_get_latest_quote)

        result = provider.get_quotes_batch(["aapl", "MSFT"])

        assert sorted(calls) == ["MSFT", "aapl"]
        assert set(result.keys()) == {"AAPL", "MSFT"}
        assert result["AAPL"].source == "yfinance"

    def test_a_failing_symbol_is_dead_lettered_not_raised(self, monkeypatch):
        from data.market_data import YFinanceProvider, MarketDataError

        provider = YFinanceProvider()

        def _fake_get_latest_quote(self, symbol):
            if symbol.upper() == "BAD":
                raise MarketDataError("no data")
            return _make_fake_quote(symbol.upper(), "yfinance")

        monkeypatch.setattr(YFinanceProvider, "get_latest_quote", _fake_get_latest_quote)

        result = provider.get_quotes_batch(["AAPL", "BAD", "MSFT"])

        assert set(result.keys()) == {"AAPL", "MSFT"}

    def test_empty_input_returns_empty_dict_without_calling_get_latest_quote(self, monkeypatch):
        from data.market_data import YFinanceProvider

        provider = YFinanceProvider()
        monkeypatch.setattr(
            YFinanceProvider, "get_latest_quote",
            lambda self, symbol: (_ for _ in ()).throw(AssertionError("must not be called")),
        )
        assert provider.get_quotes_batch([]) == {}


class TestFMPProviderGetQuotesBatch:
    """FMPProvider's real override -- one call to fmp_client.batch_quote()
    instead of N calls to fmp_client.quote().

    This account's plan refuses /batch-quote (it is in
    ``fmp_client.NOT_IN_PLAN_PATHS``), so these tests take it out of the
    table to exercise the batch mapping for a plan that serves it."""

    @pytest.fixture(autouse=True)
    def _plan_serves_batch_quote(self, monkeypatch):
        from data import fmp_client

        monkeypatch.delitem(fmp_client.NOT_IN_PLAN_PATHS, "batch-quote")

    def test_default_plan_table_goes_straight_to_per_symbol_quotes(self, monkeypatch):
        """With batch-quote in the measured table (the shipped state), no
        /batch-quote request is ever made: every symbol goes through /quote."""
        from data import fmp_client
        from data.market_data import FMPProvider

        monkeypatch.setitem(fmp_client.NOT_IN_PLAN_PATHS, "batch-quote", "measured")
        monkeypatch.setattr("data.fmp_client.batch_quote",
                            lambda symbols: (_ for _ in ()).throw(AssertionError("must not be called")))
        monkeypatch.setattr(FMPProvider, "get_latest_quote",
                            lambda self, symbol: _make_fake_quote(symbol.upper(), "fmp"))
        out = FMPProvider(api_key="test-key-abc123").get_quotes_batch(["AAPL", "MSFT"])
        assert set(out) == {"AAPL", "MSFT"}

    def test_resolves_all_symbols_via_one_batch_quote_call(self, monkeypatch):
        from data.market_data import FMPProvider

        provider = FMPProvider(api_key="test-key-abc123")
        calls = []

        def _fake_batch_quote(symbols):
            calls.append(list(symbols))
            return [
                {"symbol": "AAPL", "price": 150.25, "timestamp": _NOW_TS},
                {"symbol": "MSFT", "price": 300.5, "timestamp": _NOW_TS},
            ]

        monkeypatch.setattr("data.fmp_client.batch_quote", _fake_batch_quote)

        result = provider.get_quotes_batch(["AAPL", "MSFT"])

        assert len(calls) == 1
        assert calls[0] == ["AAPL", "MSFT"]
        assert result["AAPL"].price == pytest.approx(150.25)
        assert result["MSFT"].price == pytest.approx(300.5)
        assert result["AAPL"].source == provider.SOURCE
        assert math.isnan(result["AAPL"].bid)
        assert math.isnan(result["AAPL"].ask)

    def test_a_symbol_missing_from_the_response_is_absent_not_fabricated(self, monkeypatch):
        """CONSTRAINT #4: FMP returning fewer rows than requested symbols
        (e.g. one delisted ticker) must not fabricate a quote for it."""
        from data.market_data import FMPProvider

        provider = FMPProvider(api_key="test-key-abc123")
        monkeypatch.setattr(
            "data.fmp_client.batch_quote",
            lambda symbols: [{"symbol": "AAPL", "price": 150.0, "timestamp": _NOW_TS}],
        )

        result = provider.get_quotes_batch(["AAPL", "DELISTEDCO"])

        assert set(result.keys()) == {"AAPL"}

    def test_a_row_with_no_price_is_excluded(self, monkeypatch):
        from data.market_data import FMPProvider

        provider = FMPProvider(api_key="test-key-abc123")
        monkeypatch.setattr(
            "data.fmp_client.batch_quote",
            lambda symbols: [{"symbol": "AAPL", "price": None}],
        )

        assert provider.get_quotes_batch(["AAPL"]) == {}

    def test_a_total_request_failure_degrades_to_an_empty_dict_not_a_raise(self, monkeypatch):
        from data.market_data import FMPProvider

        provider = FMPProvider(api_key="test-key-abc123")

        def _boom(symbols):
            raise RuntimeError("FMP is down")

        monkeypatch.setattr("data.fmp_client.batch_quote", _boom)

        result = provider.get_quotes_batch(["AAPL", "MSFT"])
        assert result == {}

    def test_empty_input_returns_empty_dict_without_a_network_call(self, monkeypatch):
        from data.market_data import FMPProvider

        provider = FMPProvider(api_key="test-key-abc123")
        monkeypatch.setattr(
            "data.fmp_client.batch_quote",
            lambda symbols: (_ for _ in ()).throw(AssertionError("must not be called")),
        )
        assert provider.get_quotes_batch([]) == {}

    def test_out_of_plan_batch_endpoint_falls_back_to_per_symbol_quotes(self, monkeypatch):
        """Starter refuses /batch-quote (HTTP 402) but serves /quote. Once the
        endpoint is latched out of plan, resolve per symbol instead of
        returning an empty batch every cycle."""
        from data import fmp_client
        from data.market_data import FMPProvider, MarketDataError

        provider = FMPProvider(api_key="test-key-abc123")
        batch_calls = []

        def _refused(symbols):
            batch_calls.append(list(symbols))
            fmp_client._mark_endpoint_dead("batch-quote", "HTTP 402")
            raise fmp_client.FMPUnavailable("FMP endpoint 'batch-quote' returned HTTP 402.")

        def _single(self, symbol):
            if symbol.upper() == "BAD":
                raise MarketDataError("no quote")
            return _make_fake_quote(symbol.upper(), "fmp")

        monkeypatch.setattr("data.fmp_client.batch_quote", _refused)
        monkeypatch.setattr(FMPProvider, "get_latest_quote", _single)
        try:
            first = provider.get_quotes_batch(["AAPL", "BAD", "MSFT"])
            second = provider.get_quotes_batch(["AAPL"])
        finally:
            fmp_client.reset_fmp_rate_limiter()

        assert set(first) == {"AAPL", "MSFT"}  # BAD dead-lettered, never fabricated
        assert set(second) == {"AAPL"}
        assert len(batch_calls) == 1  # latched: the refused endpoint is not re-asked

    def test_per_symbol_fallback_has_no_wall_clock_budget(self, monkeypatch):
        """One serial FMP pass covers every symbol: there is no time budget
        that would leave a tail for a second /quote pass."""
        from data import fmp_client
        from data.market_data import FMPProvider

        provider = FMPProvider(api_key="test-key-abc123")
        assert not hasattr(FMPProvider, "_ONE_BY_ONE_BUDGET_SECONDS")
        clock = {"t": 0.0}
        monkeypatch.setattr("data.market_data.time.monotonic", lambda: clock["t"])
        calls = []

        def _single(self, symbol):
            calls.append(symbol)
            clock["t"] += 60.0  # each /quote costs a minute of wall clock
            return _make_fake_quote(symbol.upper(), "fmp")

        monkeypatch.setattr(FMPProvider, "get_latest_quote", _single)
        fmp_client._mark_endpoint_dead("batch-quote", "HTTP 402")
        try:
            out = provider.get_quotes_batch(["A", "B", "C", "D", "E"])
        finally:
            fmp_client.reset_fmp_rate_limiter()

        assert calls == ["A", "B", "C", "D", "E"]
        assert set(out) == {"A", "B", "C", "D", "E"}


class TestCompositeProviderGetQuotesBatch:
    """CompositeProvider's override -- cache-first per symbol, then one
    delegated batch call to the effective quote provider for the misses."""

    def _patched(self, **overrides):
        base = dict(
            MARKET_DATA_PROVIDER=None,
            FMP_API_KEY=None, FUNDAMENTALS_SOURCE="yahoo", FMP_FALLBACK_ENABLED=True,
        )
        base.update(overrides)
        return patch.multiple("settings.settings", **base)

    def test_cache_hits_never_reach_the_underlying_provider(self):
        from data.market_data import CompositeProvider, YFinanceProvider

        with self._patched():
            cp = CompositeProvider()
        cached_quote = _make_fake_quote("AAPL", "yfinance")
        cp._cache.put(cached_quote)

        with patch.object(
            YFinanceProvider, "get_quotes_batch",
            side_effect=AssertionError("must not be called -- AAPL is cached"),
        ):
            result = cp.get_quotes_batch(["AAPL"])

        assert result["AAPL"] is cached_quote

    def test_cache_misses_are_batched_in_one_delegated_call(self):
        from data.market_data import CompositeProvider, YFinanceProvider

        with self._patched():
            cp = CompositeProvider()

        calls = []

        def _fake_batch(symbols):
            calls.append(list(symbols))
            return {s: _make_fake_quote(s, "yfinance") for s in symbols}

        with patch.object(YFinanceProvider, "get_quotes_batch", side_effect=_fake_batch):
            result = cp.get_quotes_batch(["AAPL", "MSFT"])

        assert len(calls) == 1
        assert set(calls[0]) == {"AAPL", "MSFT"}
        assert set(result.keys()) == {"AAPL", "MSFT"}

    def test_fetched_quotes_are_written_back_to_the_cache(self):
        from data.market_data import CompositeProvider, YFinanceProvider

        with self._patched():
            cp = CompositeProvider()

        fresh_quote = _make_fake_quote("AAPL", "yfinance")
        with patch.object(
            YFinanceProvider, "get_quotes_batch", return_value={"AAPL": fresh_quote}
        ):
            cp.get_quotes_batch(["AAPL"])

        assert cp._cache.get("AAPL") is fresh_quote

    def test_mixed_cache_hit_and_miss_only_batches_the_miss(self):
        from data.market_data import CompositeProvider, YFinanceProvider

        with self._patched():
            cp = CompositeProvider()
        cached_quote = _make_fake_quote("AAPL", "yfinance")
        cp._cache.put(cached_quote)

        calls = []

        def _fake_batch(symbols):
            calls.append(list(symbols))
            return {s: _make_fake_quote(s, "yfinance") for s in symbols}

        with patch.object(YFinanceProvider, "get_quotes_batch", side_effect=_fake_batch):
            result = cp.get_quotes_batch(["AAPL", "MSFT"])

        assert calls == [["MSFT"]]
        assert set(result.keys()) == {"AAPL", "MSFT"}
        assert result["AAPL"] is cached_quote

    def test_fmp_active_delegates_to_fmp_providers_real_batch_override(self):
        """The actual efficiency win this method exists for: when FMP is the
        active provider, the batch call reaches FMPProvider.get_quotes_batch
        (one /batch-quote request), not N /quote requests."""
        from data.market_data import CompositeProvider, FMPProvider

        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="test-key", FMP_QUOTES_ENABLED=True,
        ):
            cp = CompositeProvider()

        batch_calls = []

        def _fake_fmp_batch(symbols):
            batch_calls.append(list(symbols))
            return {s: _make_fake_quote(s, "fmp") for s in symbols}

        with patch.object(FMPProvider, "get_quotes_batch", side_effect=_fake_fmp_batch):
            result = cp.get_quotes_batch(["AAPL", "MSFT"])

        assert len(batch_calls) == 1
        assert set(result.keys()) == {"AAPL", "MSFT"}
        assert all(q.source == "fmp" for q in result.values())

    def test_symbol_missing_from_fmp_batch_response_falls_back_to_yfinance(self):
        """Regression: FMP's /batch-quote response can silently omit one
        symbol's row (a coverage gap, e.g. a thinly-covered small-cap/BDC
        ticker) even though the overall request succeeded and every other
        symbol resolved fine. Before this fix, that one symbol was simply
        dropped from the batch result with no fallback attempted -- unlike
        get_latest_quote's own yfinance chain -- so a Quick Trade
        lookup for that symbol alone reported "no live quote available" even
        though yfinance could resolve it."""
        from data.market_data import (
            CompositeProvider, FMPProvider, MarketDataError, YFinanceProvider,
        )

        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="test-key", FMP_QUOTES_ENABLED=True,
        ):
            cp = CompositeProvider()

        # FMP's batch response resolves MSFT but omits CGBD entirely (no
        # exception, no error -- just a row missing from the payload).
        def _fake_fmp_batch(symbols):
            return {s: _make_fake_quote(s, "fmp") for s in symbols if s != "CGBD"}

        yf_quote = _make_fake_quote("CGBD", "yfinance")
        with patch.object(FMPProvider, "get_quotes_batch", side_effect=_fake_fmp_batch), \
             patch.object(FMPProvider, "get_latest_quote", side_effect=MarketDataError("not covered")), \
             patch.object(YFinanceProvider, "get_latest_quote", return_value=yf_quote):
            result = cp.get_quotes_batch(["MSFT", "CGBD"])

        assert set(result.keys()) == {"MSFT", "CGBD"}
        assert result["MSFT"].source == "fmp"
        assert result["CGBD"] is yf_quote
        assert result["CGBD"].source == "yfinance"

    def test_symbol_still_unresolvable_after_fallback_is_dead_lettered_not_raised(self):
        """A symbol no provider in the chain can resolve stays absent from
        the result -- never raises -- exactly like a total FMP batch
        failure already does (CONSTRAINT #6)."""
        from data.market_data import (
            CompositeProvider, FMPProvider, MarketDataError, YFinanceProvider,
        )

        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="test-key", FMP_QUOTES_ENABLED=True,
        ):
            cp = CompositeProvider()

        with patch.object(FMPProvider, "get_quotes_batch", return_value={}), \
             patch.object(FMPProvider, "get_latest_quote", side_effect=MarketDataError("nope")), \
             patch.object(YFinanceProvider, "get_latest_quote", side_effect=MarketDataError("nope either")):
            result = cp.get_quotes_batch(["BADSYM"])

        assert result == {}

    def test_whole_batch_failure_skips_fmp_single_quote_retries(self):
        """When FMP's /batch-quote returns NOTHING (a whole-request failure:
        outage, 429, cooldown open), the per-symbol fallback must go straight
        to the yfinance tail -- never issue one more FMP /quote
        request per symbol into the already failing host."""
        from data.market_data import CompositeProvider, FMPProvider, YFinanceProvider

        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="test-key", FMP_QUOTES_ENABLED=True,
        ):
            cp = CompositeProvider()

        with patch.object(FMPProvider, "get_quotes_batch", return_value={}), \
             patch.object(FMPProvider, "get_latest_quote") as fmp_single_mock, \
             patch.object(
                 YFinanceProvider, "get_latest_quote",
                 side_effect=lambda sym: _make_fake_quote(sym, "yfinance"),
             ) as yf_mock:
            result = cp.get_quotes_batch(["AAPL", "MSFT", "CGBD"])

        # The chain catches provider exceptions, so assert on the call itself.
        fmp_single_mock.assert_not_called()

        assert set(result.keys()) == {"AAPL", "MSFT", "CGBD"}
        assert all(q.source == "yfinance" for q in result.values())
        assert yf_mock.call_count == 3

    def test_fallback_disabled_never_reaches_yfinance(self):
        """FMP_FALLBACK_ENABLED=False mirrors get_latest_quote's own
        documented contract exactly: a still-missing symbol is still retried
        against FMP's own single /quote endpoint (the chain is [FMPProvider]
        alone, not skipped entirely -- ``_get_quote_via_fmp_chain``'s
        existing, unchanged behavior), but the yfinance tail is never
        appended, so a symbol FMP can't resolve either way stays absent
        rather than silently falling through to a non-FMP source."""
        from data.market_data import (
            CompositeProvider, FMPProvider, MarketDataError, YFinanceProvider,
        )

        with self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="test-key", FMP_QUOTES_ENABLED=True,
            FMP_FALLBACK_ENABLED=False,
        ):
            cp = CompositeProvider()

        def _fake_fmp_batch(symbols):
            return {s: _make_fake_quote(s, "fmp") for s in symbols if s != "CGBD"}

        with patch.object(FMPProvider, "get_quotes_batch", side_effect=_fake_fmp_batch), \
             patch.object(FMPProvider, "get_latest_quote", side_effect=MarketDataError("not covered")), \
             patch.object(
                 YFinanceProvider, "get_latest_quote",
                 side_effect=AssertionError("must not reach yfinance when fallback is disabled"),
             ):
            result = cp.get_quotes_batch(["MSFT", "CGBD"])

        assert set(result.keys()) == {"MSFT"}

    def test_empty_input_returns_empty_dict(self):
        from data.market_data import CompositeProvider

        with self._patched():
            cp = CompositeProvider()
        assert cp.get_quotes_batch([]) == {}

    def test_batch_quote_out_of_plan_hits_fmp_quote_once_per_symbol(self, monkeypatch, caplog):
        """With /batch-quote out of plan, FMP /quote is called exactly once per
        symbol (no second pass for budget leftovers) and yfinance is never
        asked when FMP answered every symbol."""
        from data import fmp_client
        from data.market_data import CompositeProvider, FMPProvider, YFinanceProvider

        patched = self._patched(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="test-key", FMP_QUOTES_ENABLED=True,
        )
        with patched:
            cp = CompositeProvider()
        symbols = [f"S{i}" for i in range(8)]
        calls = []
        clock = {"t": 0.0}
        monkeypatch.setattr("data.market_data.time.monotonic", lambda: clock["t"])

        def _single(self, symbol):
            calls.append(symbol.upper())
            clock["t"] += 10.0  # slow serial /quote: a wall-clock budget would split the pass
            return _make_fake_quote(symbol.upper(), "fmp")

        monkeypatch.setattr(FMPProvider, "get_latest_quote", _single)
        fmp_client._mark_endpoint_dead("batch-quote", "HTTP 402")
        try:
            with patched, patch.object(
                YFinanceProvider, "get_latest_quote",
                side_effect=AssertionError("yfinance must not be asked when FMP answered"),
            ):
                result = cp.get_quotes_batch(symbols)
        finally:
            fmp_client.reset_fmp_rate_limiter()

        assert sorted(calls) == sorted(symbols)  # exactly one /quote per symbol
        assert set(result) == set(symbols)
        # one pass, no "left for the next provider" budget split
        assert not [r for r in caplog.records if "budget" in r.getMessage()]


# ---------------------------------------------------------------------------
# Frozen FMP daily frame -> strictly fresher yfinance frame, WHOLE (2026-11)
# ---------------------------------------------------------------------------

class TestFMPBarsFrozenPrimary:
    """FMP answered ET with a NON-EMPTY daily frame frozen at 2026-11-11; the
    chain only fell back on a raise / empty frame, so yfinance was never
    tried. An FMP daily frame more than two completed NYSE sessions behind
    (the bar store's calendar and clock seam) is now treated as failed; a
    fallback frame replaces it WHOLE only when its last bar is strictly
    later. Store-side behavior (never persisted):
    tests/test_historical_store_stale_primary_substitution.py."""

    NOW = (2026, 11, 19, 17, 0)  # Thu after the close

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch):
        import data.historical_store as hs
        import data.market_data as md

        md.reset_provider_serve_counts()
        md._SUBSTITUTION_REPORTS.clear()
        moment = datetime(*self.NOW, tzinfo=hs._SENTIMENT_ET)
        monkeypatch.setattr(hs, "_now_et", lambda: moment)
        yield
        md.reset_provider_serve_counts()
        md._SUBSTITUTION_REPORTS.clear()

    @staticmethod
    def _bars(end: str, n: int = 30, scale: float = 1.0, tz=None) -> pd.DataFrame:
        idx = pd.bdate_range(end=end, periods=n)
        if tz:
            idx = idx.tz_localize(tz)
        close = [100.0 * scale + i * 0.1 for i in range(n)]
        return pd.DataFrame(
            {"Open": close, "High": close, "Low": close, "Close": close,
             "Volume": [1000] * n},
            index=idx,
        )

    @staticmethod
    def _patched(**overrides):
        base = dict(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
            FUNDAMENTALS_SOURCE="yahoo", FMP_FALLBACK_ENABLED=True,
            FMP_QUOTES_ENABLED=True, FMP_BARS_ENABLED=True,
        )
        base.update(overrides)
        return patch.multiple("settings.settings", **base)

    def _fetch(self, fmp_bars, yf, *, interval="1d", **settings_overrides):
        from data.market_data import CompositeProvider, FMPProvider, YFinanceProvider

        yf_kwargs = {"side_effect": yf} if isinstance(yf, BaseException) else {"return_value": yf}
        with self._patched(**settings_overrides):
            cp = CompositeProvider()
            with patch.object(FMPProvider, "get_intraday_bars", return_value=fmp_bars), \
                 patch.object(YFinanceProvider, "get_intraday_bars", **yf_kwargs) as yf_mock:
                out = cp.get_intraday_bars("ET", lookback_days=30, interval=interval)
        return out, yf_mock

    def test_frozen_fmp_and_fresher_yfinance_serves_yfinance_whole(self, caplog):
        import logging
        from data.historical_store import SUBSTITUTED_BARS_ATTR
        from data.market_data import get_provider_serve_counts

        fmp = self._bars("2026-11-11")
        yf = self._bars("2026-11-19", scale=0.97)
        with caplog.at_level(logging.WARNING, logger="data.market_data"):
            out, yf_mock = self._fetch(fmp, yf)

        yf_mock.assert_called_once()
        pd.testing.assert_frame_equal(out, yf)  # whole frame, no FMP rows spliced in
        assert out.attrs["source"] == "yfinance"
        assert out.attrs[SUBSTITUTED_BARS_ATTR] == {
            "primary_source": "fmp",
            "primary_last_bar_date": "2026-11-11",
            "served_last_bar_date": "2026-11-19",
        }
        counts = get_provider_serve_counts()
        assert counts[("bars", "yfinance")] == 1
        assert ("bars", "fmp") not in counts
        warnings = [r.getMessage() for r in caplog.records if r.levelno == logging.WARNING]
        assert len(warnings) == 1
        assert "ET" in warnings[0] and "2026-11-11" in warnings[0] and "2026-11-19" in warnings[0]

    def test_tz_aware_yfinance_index_is_compared_by_et_date(self):
        from data.historical_store import SUBSTITUTED_BARS_ATTR

        yf = self._bars("2026-11-19", scale=0.97, tz="America/New_York")
        out, _ = self._fetch(self._bars("2026-11-11"), yf)
        assert out.attrs[SUBSTITUTED_BARS_ATTR]["served_last_bar_date"] == "2026-11-19"

    def test_frozen_fmp_and_equally_stale_yfinance_keeps_fmp(self, caplog):
        import logging
        from data.historical_store import SUBSTITUTED_BARS_ATTR
        from data.market_data import get_provider_serve_counts

        fmp = self._bars("2026-11-11")
        with caplog.at_level(logging.WARNING, logger="data.market_data"):
            out, yf_mock = self._fetch(fmp, self._bars("2026-11-11", scale=0.97))

        yf_mock.assert_called_once()
        pd.testing.assert_frame_equal(out, fmp)
        assert out.attrs["source"] == "fmp"
        assert SUBSTITUTED_BARS_ATTR not in out.attrs
        assert get_provider_serve_counts()[("bars", "fmp")] == 1
        assert "no fallback provider served a fresher frame" in caplog.text

    def test_frozen_fmp_and_older_yfinance_keeps_fmp(self):
        fmp = self._bars("2026-11-11")
        out, _ = self._fetch(fmp, self._bars("2026-11-05"))
        pd.testing.assert_frame_equal(out, fmp)

    def test_frozen_fmp_and_failing_yfinance_keeps_fmp(self):
        from data.market_data import MarketDataError

        fmp = self._bars("2026-11-11")
        out, yf_mock = self._fetch(fmp, MarketDataError("yahoo down"))
        yf_mock.assert_called_once()
        pd.testing.assert_frame_equal(out, fmp)
        assert out.attrs["source"] == "fmp"

    def test_fresh_fmp_never_tries_yfinance(self):
        fmp = self._bars("2026-11-18")  # 1 completed session missing (11-19)
        out, yf_mock = self._fetch(fmp, self._bars("2026-11-19"))
        yf_mock.assert_not_called()
        pd.testing.assert_frame_equal(out, fmp)

    def test_two_sessions_behind_is_still_fresh(self):
        """The threshold is MORE than two completed sessions."""
        fmp = self._bars("2026-11-17")  # 11-18 and 11-19 missing
        out, yf_mock = self._fetch(fmp, self._bars("2026-11-19"))
        yf_mock.assert_not_called()
        pd.testing.assert_frame_equal(out, fmp)

    def test_three_sessions_behind_is_frozen(self):
        from data.historical_store import SUBSTITUTED_BARS_ATTR

        out, yf_mock = self._fetch(self._bars("2026-11-14"), self._bars("2026-11-19"))
        yf_mock.assert_called_once()
        assert SUBSTITUTED_BARS_ATTR in out.attrs

    def test_fallback_disabled_is_unchanged(self):
        from data.historical_store import SUBSTITUTED_BARS_ATTR

        fmp = self._bars("2026-11-11")
        out, yf_mock = self._fetch(fmp, self._bars("2026-11-19"), FMP_FALLBACK_ENABLED=False)
        yf_mock.assert_not_called()
        pd.testing.assert_frame_equal(out, fmp)
        assert SUBSTITUTED_BARS_ATTR not in out.attrs

    def test_intraday_interval_is_never_judged(self):
        fmp = self._bars("2026-11-11")
        out, yf_mock = self._fetch(fmp, self._bars("2026-11-19"), interval="1h")
        yf_mock.assert_not_called()
        pd.testing.assert_frame_equal(out, fmp)

    def test_repeat_substitution_warns_once(self, caplog):
        import logging
        from data.market_data import CompositeProvider, FMPProvider, YFinanceProvider

        with self._patched():
            with patch.object(FMPProvider, "get_intraday_bars", return_value=self._bars("2026-11-11")), \
                 patch.object(YFinanceProvider, "get_intraday_bars", return_value=self._bars("2026-11-19")), \
                 caplog.at_level(logging.INFO, logger="data.market_data"):
                CompositeProvider().get_intraday_bars("ET", lookback_days=30)
                CompositeProvider().get_intraday_bars("ET", lookback_days=60)  # new cache key
        subs = [r for r in caplog.records if "serving the WHOLE" in r.getMessage()]
        assert [r.levelno for r in subs] == [logging.WARNING, logging.INFO]


# ---------------------------------------------------------------------------
# Data-layer sweep 2026-11 (docs/known_issues/data_sweep_quotes_and_fmp_feeds_2026_11.md)
# ---------------------------------------------------------------------------

_BAD_FMP_PRICES = [0, 0.0, -1.5, float("nan"), float("inf"), float("-inf"), "nan"]


class TestFMPQuoteRejectsUnusablePrice:
    """P3: a 0 / negative / non-finite FMP price is treated exactly like a
    missing price -- never a Quote, so the composite falls back and caches
    nothing (CONSTRAINT #4)."""

    @pytest.mark.parametrize("bad", _BAD_FMP_PRICES)
    def test_single_quote_with_unusable_price_raises(self, monkeypatch, bad):
        from data.market_data import FMPProvider, MarketDataError

        monkeypatch.setattr(
            "data.fmp_client.quote",
            lambda symbol: [{"symbol": "AAPL", "price": bad, "timestamp": _NOW_TS}],
        )
        with pytest.raises(MarketDataError):
            FMPProvider(api_key="test-key-abc123").get_latest_quote("AAPL")

    @pytest.mark.parametrize("bad", _BAD_FMP_PRICES)
    def test_batch_row_with_unusable_price_is_absent(self, monkeypatch, bad):
        from data import fmp_client
        from data.market_data import FMPProvider

        monkeypatch.delitem(fmp_client.NOT_IN_PLAN_PATHS, "batch-quote")  # a plan that serves it

        monkeypatch.setattr(
            "data.fmp_client.batch_quote",
            lambda symbols: [
                {"symbol": "AAPL", "price": bad, "timestamp": _NOW_TS},
                {"symbol": "MSFT", "price": 300.5, "timestamp": _NOW_TS},
            ],
        )
        out = FMPProvider(api_key="test-key-abc123").get_quotes_batch(["AAPL", "MSFT"])
        assert "AAPL" not in out
        assert out["MSFT"].price == pytest.approx(300.5)
        assert math.isnan(out["MSFT"].bid) and math.isnan(out["MSFT"].ask)

    def test_composite_falls_back_to_yfinance_and_does_not_cache_zero_price(self, monkeypatch):
        from data.market_data import CompositeProvider, YFinanceProvider

        monkeypatch.setattr(
            "data.fmp_client.quote",
            lambda symbol: [{"symbol": "AAPL", "price": 0, "timestamp": _NOW_TS}],
        )
        with patch.multiple(
            "settings.settings",
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="test-key", FMP_FALLBACK_ENABLED=True,
            FMP_QUOTES_ENABLED=True, FMP_BARS_ENABLED=True, FUNDAMENTALS_SOURCE="yahoo",
        ):
            cp = CompositeProvider()
            yf_quote = _make_fake_quote("AAPL", "yfinance")
            with patch.object(YFinanceProvider, "get_latest_quote", return_value=yf_quote):
                out = cp.get_latest_quote("AAPL")
        assert out is yf_quote
        assert out.price == pytest.approx(100.0)


_COMPOSITE_FMP_SETTINGS = dict(
    MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="test-key", FMP_FALLBACK_ENABLED=True,
    FMP_QUOTES_ENABLED=True, FMP_BARS_ENABLED=True, FUNDAMENTALS_SOURCE="yahoo",
)


class TestFMPQuoteValidityB7:
    """Backlog B7 (data sweep P3) follow-up: pins the rest of the brief's
    cases on top of ``TestFMPQuoteRejectsUnusablePrice`` -- non-numeric
    strings, numeric strings and valid prices passing through unchanged, the
    bad quote never reaching the composite cache, and the composite BATCH
    path falling back to yfinance. Mocked FMP payloads only (no network)."""

    @pytest.mark.parametrize("bad", ["abc", "", "N/A", None, True, [], {}])
    def test_non_numeric_price_raises(self, monkeypatch, bad):
        from data.market_data import FMPProvider, MarketDataError

        monkeypatch.setattr(
            "data.fmp_client.quote",
            lambda symbol: [{"symbol": "AAPL", "price": bad, "timestamp": _NOW_TS}],
        )
        with pytest.raises(MarketDataError):
            FMPProvider(api_key="test-key-abc123").get_latest_quote("AAPL")

    @pytest.mark.parametrize("raw, expected", [(187.25, 187.25), (42, 42.0), ("187.25", 187.25), (1e-4, 1e-4)])
    def test_valid_price_is_unchanged(self, monkeypatch, raw, expected):
        from data.market_data import FMPProvider

        monkeypatch.setattr(
            "data.fmp_client.quote",
            lambda symbol: [{"symbol": "AAPL", "price": raw, "timestamp": _NOW_TS}],
        )
        q = FMPProvider(api_key="test-key-abc123").get_latest_quote("aapl")
        assert q.symbol == "AAPL"
        assert isinstance(q.price, float)
        assert q.price == pytest.approx(expected)
        assert q.source == "fmp"
        assert math.isnan(q.bid) and math.isnan(q.ask)

    @pytest.mark.parametrize("bad", _BAD_FMP_PRICES + ["abc"])
    def test_bad_quote_is_not_cached_and_fallback_is_consulted(self, monkeypatch, bad):
        from data.market_data import CompositeProvider, YFinanceProvider

        fmp_calls = []

        def _fmp_quote(symbol):
            fmp_calls.append(symbol)
            return [{"symbol": "AAPL", "price": bad, "timestamp": _NOW_TS}]

        monkeypatch.setattr("data.fmp_client.quote", _fmp_quote)
        with patch.multiple("settings.settings", **_COMPOSITE_FMP_SETTINGS):
            cp = CompositeProvider()
            yf_quote = _make_fake_quote("AAPL", "yfinance")
            with patch.object(
                YFinanceProvider, "get_latest_quote", return_value=yf_quote
            ) as yf_mock:
                out = cp.get_latest_quote("AAPL")
        assert fmp_calls == ["AAPL"]
        yf_mock.assert_called_once()
        assert out is yf_quote
        cached = cp._cache.get("AAPL")
        assert cached is yf_quote
        assert cached.source == "yfinance"

    def test_bad_quote_without_fallback_raises_and_caches_nothing(self, monkeypatch):
        from data.market_data import CompositeProvider, MarketDataError

        fmp_calls = []

        def _fmp_quote(symbol):
            fmp_calls.append(symbol)
            return [{"symbol": "AAPL", "price": float("nan"), "timestamp": _NOW_TS}]

        monkeypatch.setattr("data.fmp_client.quote", _fmp_quote)
        settings_no_fallback = dict(_COMPOSITE_FMP_SETTINGS, FMP_FALLBACK_ENABLED=False)
        with patch.multiple("settings.settings", **settings_no_fallback):
            cp = CompositeProvider()
            with pytest.raises(MarketDataError):
                cp.get_latest_quote("AAPL")
            assert cp._cache.get("AAPL") is None
            # A second call goes back to FMP: nothing was pinned for the TTL.
            with pytest.raises(MarketDataError):
                cp.get_latest_quote("AAPL")
        assert fmp_calls == ["AAPL", "AAPL"]

    @pytest.mark.parametrize("bad", [0, -3.0, float("nan"), "abc"])
    def test_composite_batch_bad_row_falls_back_and_is_not_cached(self, monkeypatch, bad):
        from data.market_data import CompositeProvider, YFinanceProvider

        monkeypatch.setattr(
            "data.fmp_client.batch_quote",
            lambda symbols: [
                {"symbol": "AAPL", "price": bad, "timestamp": _NOW_TS},
                {"symbol": "MSFT", "price": 300.5, "timestamp": _NOW_TS},
            ],
        )
        monkeypatch.setattr("data.fmp_client.is_endpoint_out_of_plan", lambda endpoint: False)
        # The partial batch keeps FMP's single /quote in the chain; it is bad too.
        monkeypatch.setattr(
            "data.fmp_client.quote",
            lambda symbol: [{"symbol": symbol, "price": bad, "timestamp": _NOW_TS}],
        )
        with patch.multiple("settings.settings", **_COMPOSITE_FMP_SETTINGS):
            cp = CompositeProvider()
            yf_quote = _make_fake_quote("AAPL", "yfinance")
            with patch.object(
                YFinanceProvider, "get_latest_quote", return_value=yf_quote
            ) as yf_mock:
                out = cp.get_quotes_batch(["AAPL", "MSFT"])
        yf_mock.assert_called_once()
        assert out["AAPL"] is yf_quote
        assert out["MSFT"].source == "fmp"
        assert out["MSFT"].price == pytest.approx(300.5)
        assert cp._cache.get("AAPL") is yf_quote
        assert cp._cache.get("MSFT").price == pytest.approx(300.5)


class TestYFinanceQuoteTimestampIsTheBarTime:
    """O1: a yfinance quote's ``timestamp`` is the real time of yfinance's
    newest 1-minute bar, never the fetch time; ``None`` with a reason when no
    bar time is available."""

    @staticmethod
    def _bars(ts_utc: str, close: float) -> pd.DataFrame:
        idx = pd.DatetimeIndex([pd.Timestamp(ts_utc)]).tz_convert("America/New_York")
        return pd.DataFrame({"Close": [close]}, index=idx)

    def _quote(self, fast_info, history):
        from data.market_data import YFinanceProvider

        mock_ticker = MagicMock()
        mock_ticker.fast_info = fast_info
        if isinstance(history, Exception):
            mock_ticker.history.side_effect = history
        else:
            mock_ticker.history.return_value = history
        with patch("yfinance.Ticker", return_value=mock_ticker):
            return YFinanceProvider().get_latest_quote("AAPL"), mock_ticker

    def test_last_price_quote_carries_the_newest_bar_time(self):
        q, ticker = self._quote(
            _FakeFastInfo(last_price=150.0), self._bars("2026-11-20 20:59:00+00:00", 150.0)
        )
        assert q.price == 150.0
        assert q.timestamp == datetime(2026, 11, 20, 20, 59, tzinfo=timezone.utc)
        assert q.timestamp.utcoffset().total_seconds() == 0
        assert q.timestamp_unavailable_reason is None
        assert q.is_stale is True
        assert ticker.history.call_count == 1  # at most one extra call

    def test_no_bars_gives_none_timestamp_with_reason(self):
        q, _ = self._quote(_FakeFastInfo(last_price=150.0), pd.DataFrame())
        assert q.price == 150.0
        assert q.timestamp is None
        assert q.timestamp_unavailable_reason

    def test_bar_fetch_failure_gives_none_timestamp_not_now(self):
        q, _ = self._quote(_FakeFastInfo(last_price=150.0), RuntimeError("rate limit"))
        assert q.price == 150.0
        assert q.timestamp is None
        assert q.timestamp_unavailable_reason

    def test_previous_close_fallback_with_a_newer_bar_is_not_stamped_with_it(self):
        """previous_close is yesterday's close; today's bar (a different
        price) does not date it -- age unknown, never "now"."""
        q, _ = self._quote(
            _FakeFastInfo(last_price=None, previous_close=142.0),
            self._bars("2026-11-20 15:00:00+00:00", 145.0),
        )
        assert q.price == 142.0
        assert q.timestamp is None
        assert "previous_close" in (q.timestamp_unavailable_reason or "")

    def test_previous_close_fallback_matching_the_newest_bar_uses_its_time(self):
        q, _ = self._quote(
            _FakeFastInfo(last_price=None, previous_close=142.0),
            self._bars("2026-11-19 20:59:00+00:00", 142.0),
        )
        assert q.price == 142.0
        assert q.timestamp == datetime(2026, 11, 19, 20, 59, tzinfo=timezone.utc)
        assert q.timestamp_unavailable_reason is None


class TestFMPBarsPrimarySkipStamp:
    """PR 1b (2026-12-01, docs/known_issues/price_bars_unmarked_fallback_frames_2026_12.md):
    every frame the FMP bars chain returns names its primary
    (``BARS_PRIMARY_ATTR``), and a frame a fallback served names why FMP was
    passed over (``PRIMARY_SKIP_ATTR``). Only a literal ``[]`` (``no_data``)
    and a latched out-of-plan value (``value_refused``) let the bar store keep
    the fallback's rows; a malformed payload is never ``no_data``."""

    NOW = (2026, 11, 19, 17, 0)  # Thu after the close

    @pytest.fixture(autouse=True)
    def _isolate(self, monkeypatch):
        import data.historical_store as hs
        import data.market_data as md

        md.reset_provider_serve_counts()
        md._SUBSTITUTION_REPORTS.clear()
        moment = datetime(*self.NOW, tzinfo=hs._SENTIMENT_ET)
        monkeypatch.setattr(hs, "_now_et", lambda: moment)
        yield
        md.reset_provider_serve_counts()
        md._SUBSTITUTION_REPORTS.clear()

    @staticmethod
    def _bars(end: str = "2026-11-19", n: int = 10) -> pd.DataFrame:
        idx = pd.bdate_range(end=end, periods=n)
        close = [100.0 + i * 0.1 for i in range(n)]
        return pd.DataFrame(
            {"Open": close, "High": close, "Low": close, "Close": close, "Volume": [1000] * n},
            index=idx,
        )

    @staticmethod
    def _patched(**overrides):
        base = dict(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="a-real-looking-key",
            FUNDAMENTALS_SOURCE="yahoo", FMP_FALLBACK_ENABLED=True,
            FMP_QUOTES_ENABLED=True, FMP_BARS_ENABLED=True,
        )
        base.update(overrides)
        return patch.multiple("settings.settings", **base)

    def _chain(self, *, fmp, yf=None):
        """Fetch through the real chain; ``fmp``/``yf`` are a frame or an exception."""
        from data.market_data import CompositeProvider, FMPProvider, YFinanceProvider

        def _kw(x):
            return {"side_effect": x} if isinstance(x, BaseException) else {"return_value": x}

        yf_answer = yf if yf is not None else self._bars()
        with self._patched():
            cp = CompositeProvider()
            with patch.object(FMPProvider, "get_intraday_bars", **_kw(fmp)), \
                 patch.object(YFinanceProvider, "get_intraday_bars", **_kw(yf_answer)):
                return cp.get_intraday_bars("VABK", lookback_days=10)

    @staticmethod
    def _wrapped(inner: BaseException):
        """What FMPProvider raises: its MarketDataError chained to the FMP error."""
        from data.market_data import MarketDataError

        try:
            raise MarketDataError(f"FMP bars fetch failed: {inner}") from inner
        except MarketDataError as exc:
            return exc

    # -- FMPProvider: only a literal [] is "no data" ------------------------
    def test_fmp_provider_raises_empty_bars_payload_on_a_literal_empty_list(self):
        from data.market_data import EmptyBarsPayload, FMPProvider

        with self._patched(), patch("data.fmp_client.historical_eod", return_value=[]):
            with pytest.raises(EmptyBarsPayload):
                FMPProvider(api_key="a-real-looking-key").get_intraday_bars("VABK", lookback_days=10)

    @pytest.mark.parametrize("payload", [{"Error Message": "x"}, [{"date": "2026-11-19"}], "junk", None])
    def test_malformed_payload_is_a_plain_error_never_no_data(self, payload):
        from data.market_data import EmptyBarsPayload, FMPProvider, MarketDataError

        with self._patched(), patch("data.fmp_client.historical_eod", return_value=payload):
            with pytest.raises(MarketDataError) as info:
                FMPProvider(api_key="a-real-looking-key").get_intraday_bars("VABK", lookback_days=10)
        assert not isinstance(info.value, EmptyBarsPayload)

    # -- Chain stamps ----------------------------------------------------------
    def test_fmp_frame_names_the_primary_and_no_skip(self):
        from data.historical_store import BARS_PRIMARY_ATTR, PRIMARY_SKIP_ATTR

        out = self._chain(fmp=self._bars())
        assert out.attrs["source"] == "fmp"
        assert out.attrs[BARS_PRIMARY_ATTR] == "fmp"
        assert PRIMARY_SKIP_ATTR not in out.attrs

    def test_literal_empty_list_end_to_end_is_no_data(self):
        """Real FMPProvider over a patched fmp_client: FMP answered []."""
        from data.historical_store import BARS_PRIMARY_ATTR, PRIMARY_SKIP_ATTR
        from data.market_data import CompositeProvider, YFinanceProvider

        with self._patched():
            cp = CompositeProvider()
            with patch("data.fmp_client.historical_eod", return_value=[]), \
                 patch.object(YFinanceProvider, "get_intraday_bars", return_value=self._bars()):
                out = cp.get_intraday_bars("VABK", lookback_days=10)
        assert out.attrs["source"] == "yfinance"
        assert out.attrs[BARS_PRIMARY_ATTR] == "fmp"
        assert out.attrs[PRIMARY_SKIP_ATTR] == "no_data"

    def test_latched_param_value_end_to_end_is_value_refused(self):
        from data import fmp_client
        from data.historical_store import PRIMARY_SKIP_ATTR
        from data.market_data import CompositeProvider, YFinanceProvider

        skip = fmp_client.FMPRequestSkipped("'^VIX' is outside the plan", "dead_param_value")
        with self._patched():
            cp = CompositeProvider()
            with patch("data.fmp_client.historical_eod", side_effect=skip), \
                 patch.object(YFinanceProvider, "get_intraday_bars", return_value=self._bars()):
                out = cp.get_intraday_bars("^VIX", lookback_days=10)
        assert out.attrs[PRIMARY_SKIP_ATTR] == "value_refused"

    @pytest.mark.parametrize(
        "make_inner, expected",
        [
            (lambda fc: fc.FMPUnavailable("429", kind="http_429"), "outage"),
            (lambda fc: fc.FMPUnavailable("quota", kind="http_quota"), "outage"),
            (lambda fc: fc.FMPUnavailable("net", kind="transport"), "outage"),
            (lambda fc: fc.FMPRequestSkipped("cooldown open", "cooldown"), "outage"),
            # A first-time value refusal is not latched yet: not storable.
            (lambda fc: fc.FMPUnavailable("premium value", kind="param_value_refused"), "error"),
            (lambda fc: fc.FMPUnavailable("bad key", kind="auth_401"), "error"),
            (lambda fc: fc.FMPRequestSkipped("no key", "no_api_key"), "error"),
            (lambda fc: fc.FMPRequestSkipped("dead", "dead_endpoint"), "error"),
            (lambda fc: fc.FMPNotFound("404"), "error"),
        ],
    )
    def test_skip_reason_for_each_fmp_failure(self, make_inner, expected):
        from data import fmp_client
        from data.historical_store import PRIMARY_SKIP_ATTR

        out = self._chain(fmp=self._wrapped(make_inner(fmp_client)))
        assert out.attrs["source"] == "yfinance"
        assert out.attrs[PRIMARY_SKIP_ATTR] == expected

    def test_malformed_payload_error_is_error_not_no_data(self):
        from data.historical_store import PRIMARY_SKIP_ATTR
        from data.market_data import MarketDataError

        out = self._chain(fmp=MarketDataError("FMP returned an empty/malformed EOD bars payload"))
        assert out.attrs[PRIMARY_SKIP_ATTR] == "error"

    def test_value_refusal_only_counts_as_an_explicit_cause(self):
        """An exception merely raised while handling a skip (``__context__``)
        is not that skip."""
        from data import fmp_client
        from data.market_data import MarketDataError, _primary_bars_skip_reason

        try:
            try:
                raise fmp_client.FMPRequestSkipped("x", "dead_param_value")
            except fmp_client.FMPRequestSkipped:
                raise MarketDataError("unrelated parse failure")
        except MarketDataError as exc:
            assert _primary_bars_skip_reason(exc) == "error"

    def test_frozen_primary_substitute_is_stamped_frozen(self):
        from data.historical_store import BARS_PRIMARY_ATTR, PRIMARY_SKIP_ATTR, SUBSTITUTED_BARS_ATTR

        out = self._chain(fmp=self._bars(end="2026-11-11"), yf=self._bars(end="2026-11-19"))
        assert SUBSTITUTED_BARS_ATTR in out.attrs
        assert out.attrs[BARS_PRIMARY_ATTR] == "fmp"
        assert out.attrs[PRIMARY_SKIP_ATTR] == "frozen"

    def test_frozen_primary_kept_when_no_fresher_fallback_carries_no_skip(self):
        from data.historical_store import PRIMARY_SKIP_ATTR

        out = self._chain(fmp=self._bars(end="2026-11-11"), yf=self._bars(end="2026-11-11"))
        assert out.attrs["source"] == "fmp"
        assert PRIMARY_SKIP_ATTR not in out.attrs

    def test_cached_frame_keeps_the_stamps(self):
        from data.historical_store import BARS_PRIMARY_ATTR, PRIMARY_SKIP_ATTR
        from data.market_data import CompositeProvider, FMPProvider, MarketDataError, YFinanceProvider

        with self._patched():
            cp = CompositeProvider()
            with patch.object(FMPProvider, "get_intraday_bars", side_effect=MarketDataError("down")), \
                 patch.object(YFinanceProvider, "get_intraday_bars", return_value=self._bars()) as yf:
                cp.get_intraday_bars("VABK", lookback_days=10)
                second = cp.get_intraday_bars("VABK", lookback_days=10)  # _BarsCache hit
        assert yf.call_count == 1
        assert second.attrs[BARS_PRIMARY_ATTR] == "fmp"
        assert second.attrs[PRIMARY_SKIP_ATTR] == "error"
# ---------------------------------------------------------------------------
# FMP plan PR 2a: beta day cache and the ET clock
# ---------------------------------------------------------------------------
class TestFMPBetaDayCacheAndEtClock:
    def _provider(self, monkeypatch, betas):
        from data import fmp_fundamentals
        from data.market_data import FMPProvider

        provider = FMPProvider(api_key="test-key-abc123")
        series = pd.Series([0.01, -0.02, 0.005])
        monkeypatch.setattr(provider, "_daily_returns", lambda symbol: series)
        monkeypatch.setattr(provider, "_spy_returns", lambda: series)
        calls = []

        def fake_beta(stock, market):
            calls.append(1)
            return betas.pop(0)

        monkeypatch.setattr(fmp_fundamentals, "compute_beta", fake_beta)
        return provider, calls

    def test_beta_is_computed_once_per_symbol_per_et_date(self, monkeypatch):
        import data.market_data as md

        day = {"d": date(2026, 12, 1)}
        monkeypatch.setattr(md, "_et_today", lambda: day["d"])
        provider, calls = self._provider(monkeypatch, [1.2, 1.3])
        assert provider._compute_beta("aapl") == pytest.approx(1.2)
        assert provider._compute_beta("AAPL") == pytest.approx(1.2)
        assert len(calls) == 1
        day["d"] = date(2026, 12, 2)
        assert provider._compute_beta("AAPL") == pytest.approx(1.3)
        assert len(calls) == 2
        assert all(k[1] == date(2026, 12, 2) for k in md._BETA_DAY_CACHE)  # old day dropped

    def test_a_beta_cached_before_the_close_is_recomputed_once_the_bar_is_final(self, monkeypatch):
        """Batch review 2026-12-01: a mid-session beta includes today's
        unfinished bar, so it is reused only until the 16:30 ET cutoff."""
        import data.market_data as md

        monkeypatch.setattr(md, "_et_today", lambda: date(2026, 12, 1))
        state = {"after": False}
        monkeypatch.setattr(md, "_et_after_bar_cutoff", lambda: state["after"])
        provider, calls = self._provider(monkeypatch, [1.2, 1.25])
        assert provider._compute_beta("AAPL") == pytest.approx(1.2)
        assert provider._compute_beta("AAPL") == pytest.approx(1.2)
        state["after"] = True
        assert provider._compute_beta("AAPL") == pytest.approx(1.25)
        assert provider._compute_beta("AAPL") == pytest.approx(1.25)
        assert len(calls) == 2

    def test_after_bar_cutoff_reads_the_store_clock(self, monkeypatch):
        import data.historical_store as hs
        import data.market_data as md

        et = hs._SENTIMENT_ET
        monkeypatch.setattr(hs, "_now_et", lambda: datetime(2026, 12, 1, 16, 29, tzinfo=et))
        assert md._et_after_bar_cutoff() is False
        monkeypatch.setattr(hs, "_now_et", lambda: datetime(2026, 12, 1, 16, 30, tzinfo=et))
        assert md._et_after_bar_cutoff() is True

    def test_a_nan_beta_is_not_cached(self, monkeypatch):
        import data.market_data as md

        monkeypatch.setattr(md, "_et_today", lambda: date(2026, 12, 1))
        provider, calls = self._provider(monkeypatch, [float("nan"), 0.9])
        assert math.isnan(provider._compute_beta("MSFT"))
        assert provider._compute_beta("MSFT") == pytest.approx(0.9)
        assert len(calls) == 2

    def test_eod_window_ends_on_the_et_date_not_the_host_date(self, monkeypatch):
        from zoneinfo import ZoneInfo

        import data.historical_store as hs
        from data import fmp_client
        from data.market_data import FMPProvider

        # 23:30 ET on 12-01 is already 12-02 in UTC.
        monkeypatch.setattr(hs, "_now_et", lambda: datetime(2026, 12, 1, 23, 30, tzinfo=ZoneInfo("America/New_York")))
        seen = {}

        def fake_eod(symbol, *, variant, from_date=None, to_date=None):
            seen["to"] = to_date
            return [{"date": "2026-12-01", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}]

        monkeypatch.setattr(fmp_client, "historical_eod", fake_eod)
        FMPProvider(api_key="test-key-abc123").get_intraday_bars("SPY", lookback_days=5)
        assert seen["to"] == "2026-12-01"
        FMPProvider(api_key="test-key-abc123")._fetch_daily_returns("SPY")
        assert seen["to"] == "2026-12-01"
