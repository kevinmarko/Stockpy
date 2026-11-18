"""
tests/test_fmp_first_feature_paths.py
=====================================
Behavior tests for the 2026-11 change that routed every feature-code yfinance
call through ``data.market_data``'s provider layer (FMP first, yfinance only
as the provider's logged fallback). The static guard is
``tests/test_no_direct_yfinance_in_feature_code.py``; this file proves each
former bypass site now asks the provider, keeps its output contract, and makes
no Yahoo call when FMP answers.

Every provider is mocked and ``yfinance.Ticker`` / ``yfinance.download`` are
patched to raise wherever a Yahoo call would be a regression, so nothing here
touches the network. ``DataEngine(fred_api_key=None)`` is constructed the way
``tests/test_data_engine_fetch_concurrency.py`` does (no FRED client).
"""
from __future__ import annotations

import logging
from datetime import date, datetime
from unittest.mock import MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from data_engine import DataEngine

_YF_FORBIDDEN = AssertionError("a direct Yahoo call is a regression here")


def _ohlcv(start: str = "2025-01-01", periods: int = 5, tz=None) -> pd.DataFrame:
    idx = pd.date_range(start, periods=periods, freq="B", tz=tz)
    close = np.linspace(100.0, 104.0, periods)
    return pd.DataFrame(
        {"Open": close, "High": close + 1, "Low": close - 1, "Close": close,
         "Volume": [1_000] * periods},
        index=idx,
    )


def _no_yahoo():
    """Patch both yfinance entry points to blow up if anything calls them."""
    return (
        patch("yfinance.Ticker", side_effect=_YF_FORBIDDEN),
        patch("yfinance.download", side_effect=_YF_FORBIDDEN),
    )


# --------------------------------------------------------------------------- #
# 1. DataEngine.fetch_fundamentals_raw -- dividends
# --------------------------------------------------------------------------- #
class TestFetchFundamentalsRawDividends:
    def _run(self, provider, monkeypatch, tickers=("AAPL",)):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 1)
        t, d = _no_yahoo()
        with t, d, patch("data.market_data.get_provider", return_value=provider):
            return DataEngine(fred_api_key=None).fetch_fundamentals_raw(list(tickers))

    def test_fmp_dividends_series_is_used_and_no_yahoo_call(self, monkeypatch):
        series = pd.Series([0.25, 0.26], index=pd.to_datetime(["2025-05-01", "2025-08-01"]))
        provider = MagicMock()
        provider.get_fundamentals.return_value = {
            "trailingPE": 20.0, "_source": "fmp", "_dividends_series": series,
        }
        out = self._run(provider, monkeypatch)
        assert out["AAPL"]["dividends"] is series
        provider.get_dividends.assert_not_called()

    def test_fmp_empty_dividends_series_means_no_dividends_no_extra_call(self, monkeypatch):
        provider = MagicMock()
        provider.get_fundamentals.return_value = {
            "_source": "fmp", "_dividends_series": pd.Series(dtype="float64"),
        }
        out = self._run(provider, monkeypatch)
        assert out["AAPL"]["dividends"].empty
        provider.get_dividends.assert_not_called()

    def test_fallback_fundamentals_ask_provider_get_dividends(self, monkeypatch):
        """Yahoo-fallback fundamentals carry no _dividends_series: the dividend
        history then comes from CompositeProvider.get_dividends, never a
        direct yfinance call from data_engine."""
        series = pd.Series([0.5], index=pd.to_datetime(["2024-06-01"]))
        provider = MagicMock()
        provider.get_fundamentals.return_value = {"trailingPE": 15.0, "_source": "yahoo_computed"}
        provider.get_dividends.return_value = series
        out = self._run(provider, monkeypatch)
        provider.get_dividends.assert_called_once_with("AAPL")
        pd.testing.assert_series_equal(out["AAPL"]["dividends"], series)

    def test_provider_dividends_unavailable_degrades_to_empty_series(self, monkeypatch):
        provider = MagicMock()
        provider.get_fundamentals.return_value = {"trailingPE": 15.0}
        provider.get_dividends.return_value = None
        out = self._run(provider, monkeypatch)
        assert isinstance(out["AAPL"]["dividends"], pd.Series)
        assert out["AAPL"]["dividends"].empty
        assert out["AAPL"]["info"] == {"trailingPE": 15.0}

    def test_fmp_series_feeds_dividend_growth_rate(self):
        """The FMP series' shape (tz-naive DatetimeIndex) works in the DTO's
        CAGR math exactly like the yfinance series did.

        A current quarterly payer raising 10% a year, with a fixed ``as_of``:
        the DGR rule compares trailing-12-month sums anchored at the last
        regular payment and is NaN for a stale payer (no payment for 1.5
        intervals + 30 days), so the fixture must not age with the calendar."""
        from data.fmp_fundamentals import _dividends_to_series
        from dto_models import FundamentalDataDTO

        as_of = datetime(2026, 11, 18)
        last = pd.Timestamp("2026-10-10")
        rows = []
        for i in range(16):  # four years of quarterly payments, newest first
            paid = last - pd.DateOffset(months=3 * i)
            amount = 0.0605 / (1.10 ** (i // 4))
            rows.append({"date": paid.strftime("%Y-%m-%d"), "adjDividend": amount,
                         "dividend": amount})
        dgr = FundamentalDataDTO._calculate_dividend_growth_rate(
            {}, _dividends_to_series(rows), as_of=as_of)
        assert dgr == pytest.approx(0.10, abs=1e-6)


# --------------------------------------------------------------------------- #
# 2. data.fmp_fundamentals._dividends_to_series -- split-adjusted values
# --------------------------------------------------------------------------- #
class TestDividendsToSeriesSplitAdjusted:
    def test_prefers_adj_dividend_across_a_split(self):
        """NVDA-shaped payload (verified live 2026-11-18): the 2024-03 row,
        before the 10:1 split, reads dividend=0.04, adjDividend=0.004."""
        from data.fmp_fundamentals import _dividends_to_series

        series = _dividends_to_series([
            {"date": "2024-06-11", "adjDividend": 0.01, "dividend": 0.01},
            {"date": "2024-03-05", "adjDividend": 0.004, "dividend": 0.04},
        ])
        assert series.loc[pd.Timestamp("2024-03-05")] == pytest.approx(0.004)
        assert series.index.tz is None
        assert list(series.index) == sorted(series.index)

    def test_falls_back_to_dividend_without_adj_field(self):
        from data.fmp_fundamentals import _dividends_to_series

        series = _dividends_to_series([{"date": "2025-01-02", "dividend": 0.3}])
        assert series.iloc[0] == pytest.approx(0.3)


# --------------------------------------------------------------------------- #
# 3. CompositeProvider.get_dividends -- FMP first, yfinance only as fallback
# --------------------------------------------------------------------------- #
def _composite_with_fmp_fundamentals(monkeypatch, *, fallback: bool = True):
    from data.market_data import CompositeProvider, FMPProvider

    monkeypatch.setattr("data.market_data.settings.FMP_FUNDAMENTALS_ENABLED", True)
    monkeypatch.setattr("data.market_data.settings.FMP_FALLBACK_ENABLED", fallback)
    cp = CompositeProvider.__new__(CompositeProvider)
    cp._fundamentals_provider = FMPProvider(api_key="test-key")
    return cp


def _chain_fallback_rule():
    from observability import data_health as dh

    return next(r for r in dh.LOG_RULES if r.kind == "provider_chain_fallback")


class TestCompositeGetDividends:
    def setup_method(self):
        from data.market_data import reset_provider_serve_counts
        reset_provider_serve_counts()

    def test_fmp_serves_and_yahoo_is_not_called(self, monkeypatch):
        from data.market_data import get_provider_serve_counts

        cp = _composite_with_fmp_fundamentals(monkeypatch)
        payload = [{"date": "2025-08-11", "adjDividend": 0.25, "dividend": 0.25}]
        t, d = _no_yahoo()
        with t, d, patch("data.fmp_client.dividends", return_value=payload) as fmp_div:
            series = cp.get_dividends("aapl")
            again = cp.get_dividends("AAPL")  # served from the in-process cache
        fmp_div.assert_called_once_with("AAPL")
        assert series.iloc[0] == pytest.approx(0.25)
        pd.testing.assert_series_equal(series, again)
        assert get_provider_serve_counts()[("dividends", "fmp")] == 1

    def test_fmp_failure_falls_back_to_yfinance_with_warning(self, monkeypatch, caplog):
        from data.fmp_client import FMPUnavailable
        from data.market_data import get_provider_serve_counts

        cp = _composite_with_fmp_fundamentals(monkeypatch)
        yf_divs = pd.Series(
            [0.24, 0.25],
            index=pd.DatetimeIndex(["2025-05-09", "2025-08-11"]).tz_localize("America/New_York"),
        )
        ticker = MagicMock()
        ticker.dividends = yf_divs
        with patch("data.fmp_client.dividends", side_effect=FMPUnavailable("cooldown")), \
                patch("yfinance.Ticker", return_value=ticker), \
                caplog.at_level(logging.WARNING, logger="data.market_data"):
            series = cp.get_dividends("KO")
        assert series.index.tz is None
        assert list(series.values) == [0.24, 0.25]
        assert get_provider_serve_counts()[("dividends", "yfinance")] == 1
        # The fallback WARNING is the line observability/data_health.py counts.
        rule = _chain_fallback_rule()
        assert any(rule.pattern.search(rec.getMessage()) for rec in caplog.records)

    def test_fallback_disabled_returns_none_without_yahoo(self, monkeypatch):
        from data.fmp_client import FMPUnavailable

        cp = _composite_with_fmp_fundamentals(monkeypatch, fallback=False)
        t, d = _no_yahoo()
        with t, d, patch("data.fmp_client.dividends", side_effect=FMPUnavailable("down")):
            assert cp.get_dividends("KO") is None

    def test_non_fmp_fundamentals_config_uses_yfinance(self, monkeypatch):
        """FUNDAMENTALS_SOURCE not 'fmp': the operator chose Yahoo, so the
        chain is yfinance alone (the pre-2026-11 behavior)."""
        from data.market_data import CompositeProvider, YahooFundamentalsProvider

        cp = CompositeProvider.__new__(CompositeProvider)
        cp._fundamentals_provider = YahooFundamentalsProvider()
        ticker = MagicMock()
        ticker.dividends = pd.Series([0.1], index=pd.DatetimeIndex(["2025-01-02"]))
        with patch("data.fmp_client.dividends", side_effect=_YF_FORBIDDEN), \
                patch("yfinance.Ticker", return_value=ticker):
            series = cp.get_dividends("T")
        assert series.iloc[0] == pytest.approx(0.1)


# --------------------------------------------------------------------------- #
# 4. DataEngine.fetch_technical_raw -- provider bars, same output contract
# --------------------------------------------------------------------------- #
class TestFetchTechnicalRawViaProvider:
    def test_routes_through_provider_with_2y_window_and_keeps_shape(self, monkeypatch):
        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 4)
        provider = MagicMock()
        provider.get_intraday_bars.side_effect = lambda symbol, lookback_days=None, **_kw: _ohlcv()
        t, d = _no_yahoo()
        with t, d, patch("data.market_data.get_provider", return_value=provider):
            out = DataEngine(fred_api_key=None).fetch_technical_raw(["AAPL", "SPY"])

        assert set(out) == {"AAPL", "SPY"}
        for df in out.values():
            assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]
            assert isinstance(df.index, pd.DatetimeIndex)
            assert df.index.tz is None
        for call in provider.get_intraday_bars.call_args_list:
            assert call.kwargs["lookback_days"] == 504

    def test_provider_error_dead_letters_one_symbol(self, monkeypatch):
        from data.market_data import MarketDataError
        from data.partial_results import PartialResults

        monkeypatch.setattr("data_engine.settings.DATA_FETCH_MAX_CONCURRENCY", 2)

        def _bars(symbol, lookback_days=None, **_kw):
            if symbol == "BAD":
                raise MarketDataError("All bars providers in the FMP fallback chain failed")
            return _ohlcv()

        provider = MagicMock()
        provider.get_intraday_bars.side_effect = _bars
        sink = PartialResults()
        with patch("data.market_data.get_provider", return_value=provider):
            out = DataEngine(fred_api_key=None).fetch_technical_raw(["AAPL", "BAD"], sink=sink)
        assert set(out) == {"AAPL"}
        assert sink.no_data_snapshot() == frozenset({"BAD"})


# --------------------------------------------------------------------------- #
# 5. CompositeProvider.get_daily_bars_between -- the ranged bars route
# --------------------------------------------------------------------------- #
class TestCompositeDailyBarsBetween:
    def _composite_with_fmp_bars(self, monkeypatch, *, fallback: bool = True):
        from data.market_data import CompositeProvider, FMPProvider

        monkeypatch.setattr("data.market_data.settings.FMP_BARS_ENABLED", True)
        monkeypatch.setattr("data.market_data.settings.FMP_FALLBACK_ENABLED", fallback)
        cp = CompositeProvider.__new__(CompositeProvider)
        cp._quote_provider = FMPProvider(api_key="test-key")
        return cp

    def test_fmp_full_range_serves_the_exact_window(self, monkeypatch):
        cp = self._composite_with_fmp_bars(monkeypatch)
        payload = [
            {"date": d.strftime("%Y-%m-%d"), "adjOpen": 1.0, "adjHigh": 1.0,
             "adjLow": 1.0, "adjClose": 1.0 + i, "volume": 10}
            for i, d in enumerate(pd.bdate_range("2019-12-30", "2020-01-10"))
        ]
        t, d = _no_yahoo()
        with t, d, patch("data.fmp_client.historical_eod_full_range", return_value=payload) as full:
            df = cp.get_daily_bars_between("spy", "2020-01-01", "2020-01-08")
        kwargs = full.call_args.kwargs
        assert (kwargs["from_date"], kwargs["to_date"]) == ("2020-01-01", "2020-01-08")
        assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]
        assert df.index.min() >= pd.Timestamp("2020-01-01")
        assert df.index.max() <= pd.Timestamp("2020-01-08")
        assert df.index.tz is None

    def test_fmp_failure_falls_back_to_yfinance_ranged_bars(self, monkeypatch):
        from data.fmp_client import FMPUnavailable
        from data.market_data import YFinanceProvider, get_provider_serve_counts, reset_provider_serve_counts

        reset_provider_serve_counts()
        cp = self._composite_with_fmp_bars(monkeypatch)
        bars = _ohlcv(start="2013-01-02", periods=5)
        with patch("data.fmp_client.historical_eod_full_range", side_effect=FMPUnavailable("down")), \
                patch.object(YFinanceProvider, "get_daily_bars_between", return_value=bars) as yf_bars:
            df = cp.get_daily_bars_between("SPY", "2013-01-01", "2014-12-31")
        yf_bars.assert_called_once_with("SPY", date(2013, 1, 1), date(2014, 12, 31))
        pd.testing.assert_frame_equal(df, bars)
        assert get_provider_serve_counts()[("bars", "yfinance")] == 1

    def test_yfinance_ranged_bars_shape_and_inclusive_end(self):
        """The fallback keeps yf.download(start, end)'s reach (any historical
        window, not just the last 5y) and returns the bar-shape contract."""
        from data.market_data import YFinanceProvider

        raw = _ohlcv(start="2013-01-02", periods=6, tz="America/New_York")
        raw["Dividends"] = 0.0
        raw["Stock Splits"] = 0.0
        ticker = MagicMock()
        ticker.history.return_value = raw
        with patch("yfinance.Ticker", return_value=ticker):
            df = YFinanceProvider().get_daily_bars_between("SPY", date(2013, 1, 2), date(2013, 1, 8))
        kwargs = ticker.history.call_args.kwargs
        assert (kwargs["start"], kwargs["end"]) == ("2013-01-02", "2013-01-09")
        assert list(df.columns) == ["Open", "High", "Low", "Close", "Volume"]
        assert df.index.tz is None
        assert df.index.max() == pd.Timestamp("2013-01-08")

    def test_fallback_disabled_raises_without_yahoo(self, monkeypatch):
        from data.fmp_client import FMPUnavailable
        from data.market_data import MarketDataError

        cp = self._composite_with_fmp_bars(monkeypatch, fallback=False)
        t, d = _no_yahoo()
        with t, d, patch("data.fmp_client.historical_eod_full_range",
                         side_effect=FMPUnavailable("down")):
            with pytest.raises(MarketDataError):
                cp.get_daily_bars_between("SPY", "2020-01-01", "2020-02-01")


# --------------------------------------------------------------------------- #
# 6. allocators/dual_momentum.py -- provider when no price_data is supplied
# --------------------------------------------------------------------------- #
class TestDualMomentumUsesProvider:
    def test_decide_without_price_data_reads_the_provider(self):
        from allocators.dual_momentum import DualMomentumAllocator

        as_of = date(2025, 6, 2)
        idx = pd.bdate_range(end=pd.Timestamp(as_of) - pd.offsets.BDay(1), periods=320)
        paths = {
            "SPY": np.linspace(100, 140, len(idx)),   # +40%: the risky winner
            "VEU": np.linspace(100, 110, len(idx)),
            "BIL": np.linspace(100, 101, len(idx)),
        }

        def _between(symbol, start, end):
            return pd.DataFrame({"Close": paths[symbol]}, index=idx)

        provider = MagicMock()
        provider.get_daily_bars_between.side_effect = _between
        t, d = _no_yahoo()
        with t, d, patch("data.market_data.get_provider", return_value=provider):
            alloc = DualMomentumAllocator().decide(as_of)

        assert alloc == {"SPY": 1.0}
        asked = {c.args[0] for c in provider.get_daily_bars_between.call_args_list}
        assert asked == {"SPY", "VEU", "BIL"}
        for call in provider.get_daily_bars_between.call_args_list:
            assert call.args[2] == as_of  # window ends on the decision date

    def test_backtest_history_fetch_reads_the_provider(self):
        from allocators.dual_momentum import DualMomentumAllocator

        provider = MagicMock()
        provider.get_daily_bars_between.return_value = _ohlcv(periods=3)
        t, d = _no_yahoo()
        with t, d, patch("data.market_data.get_provider", return_value=provider):
            hist = DualMomentumAllocator()._fetch_history(date(2025, 1, 1), date(2025, 3, 1))
        assert set(hist) == {"SPY", "VEU", "BIL"}


# --------------------------------------------------------------------------- #
# 7. research_engine.fetch_returns_for_clustering -- provider bars
# --------------------------------------------------------------------------- #
class TestClusteringReturnsUseProvider:
    def test_returns_frame_from_provider_closes(self):
        from research_engine import fetch_returns_for_clustering

        bars = {"AAPL": _ohlcv(periods=6), "MSFT": _ohlcv(periods=6)}
        bars["MSFT"]["Close"] = bars["MSFT"]["Close"] * 2 + 1
        provider = MagicMock()
        provider.get_intraday_bars.side_effect = lambda sym, lookback_days=None: (
            bars[sym] if sym in bars else pd.DataFrame()
        )
        t, d = _no_yahoo()
        with t, d, patch("data.market_data.get_provider", return_value=provider):
            out = fetch_returns_for_clustering(["AAPL", "MSFT", "NODATA"], lookback_days=60)

        assert list(out.columns) == ["AAPL", "MSFT"]  # NODATA omitted, not zero-filled
        expected = bars["AAPL"]["Close"].pct_change().dropna()
        np.testing.assert_allclose(out["AAPL"].values, expected.values)
        assert {c.kwargs["lookback_days"] for c in provider.get_intraday_bars.call_args_list} == {63}


# --------------------------------------------------------------------------- #
# 8. validation/harness.py -- SPY fallback tier and CLI default data
# --------------------------------------------------------------------------- #
class TestHarnessSpyViaProvider:
    def test_fallback_tier_reads_provider(self):
        from validation.harness import _spy_return_series_yfinance

        bars = _ohlcv(start="2020-01-01", periods=6)
        provider = MagicMock()
        provider.get_daily_bars_between.return_value = bars
        t, d = _no_yahoo()
        with t, d, patch("data.market_data.get_provider", return_value=provider):
            out = _spy_return_series_yfinance(bars.index, "2020-01-01", "2020-01-10")
        provider.get_daily_bars_between.assert_called_once_with("SPY", "2020-01-01", "2020-01-10")
        pd.testing.assert_series_equal(
            out, bars["Close"].pct_change().reindex(bars.index), check_names=False,
        )

    def test_fallback_tier_failure_is_none(self):
        from data.market_data import MarketDataError
        from validation.harness import _spy_return_series_yfinance

        provider = MagicMock()
        provider.get_daily_bars_between.side_effect = MarketDataError("all failed")
        with patch("data.market_data.get_provider", return_value=provider):
            assert _spy_return_series_yfinance(pd.DatetimeIndex([]), "2020-01-01", "2020-01-10") is None

    def test_run_without_inputs_fetches_spy_via_provider(self, tmp_path):
        from data.market_data import MarketDataError
        from execution.cost_model import TieredCostModel
        from validation.harness import StrategyValidationHarness

        provider = MagicMock()
        provider.get_daily_bars_between.side_effect = MarketDataError("all failed")
        harness = StrategyValidationHarness(
            strategy_fn=lambda *a: [],
            universe_fn=lambda d: [],
            cost_model=TieredCostModel(),
            reports_dir=str(tmp_path),
            record_to_history_db=False,
        )
        t, d = _no_yahoo()
        with t, d, patch("data.market_data.get_provider", return_value=provider), \
                patch("validation.harness.get_universe_with_survivorship_warning",
                      return_value=([], {"data_unavailable": True})):
            with pytest.raises(RuntimeError, match="Failed to download validation data"):
                harness.run("2020-01-01", "2020-06-30")
        provider.get_daily_bars_between.assert_called_once_with("SPY", "2020-01-01", "2020-06-30")
