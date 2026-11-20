"""
tests/test_price_provider.py
=============================
Tests for pilots/price_provider.py. Mocks `data.market_data.get_provider()`
(the CompositeProvider quote path this module now routes through) rather
than `data.fmp_client` directly -- price_provider.py no longer talks to FMP
on its own, per CLAUDE.md's "all quote fetches MUST go through
CompositeProvider" data-layer convention.
"""

import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from data.market_data import MarketDataError, Quote
from pilots.price_provider import get_current_price, get_latest_prices, get_stock_quote


def _mock_quote(price: float) -> Quote:
    return Quote(
        symbol="AAPL",
        price=price,
        bid=price - 0.05,
        ask=price + 0.05,
        timestamp=datetime.now(timezone.utc),
        is_stale=False,
        source="fmp",
    )


@patch("data.market_data.get_provider")
def test_get_stock_quote_extracts_live_price(mock_get_provider):
    mock_provider = MagicMock()
    mock_provider.get_latest_quote.return_value = _mock_quote(220.50)
    mock_get_provider.return_value = mock_provider

    quote = get_stock_quote("AAPL")
    assert quote["symbol"] == "AAPL"
    assert quote["price"] == 220.50
    assert quote["previousClose"] == 220.50


@patch("data.market_data.get_provider")
def test_get_stock_quote_degrades_to_zeros_on_provider_failure(mock_get_provider):
    mock_provider = MagicMock()
    mock_provider.get_latest_quote.side_effect = MarketDataError("no quote available")
    mock_get_provider.return_value = mock_provider

    quote = get_stock_quote("UNKNOWN")
    assert quote["symbol"] == "UNKNOWN"
    assert quote["price"] == 0.0
    assert quote["previousClose"] == 0.0


@patch("data.market_data.get_provider")
def test_get_current_price_prefers_live_price(mock_get_provider):
    mock_provider = MagicMock()
    mock_provider.get_latest_quote.return_value = _mock_quote(220.50)
    mock_get_provider.return_value = mock_provider

    price = get_current_price("AAPL")
    assert price == 220.50


@patch("data.market_data.get_provider")
def test_get_current_price_falls_back_to_explicit_fallback(mock_get_provider):
    mock_provider = MagicMock()
    mock_provider.get_latest_quote.side_effect = MarketDataError("no quote available")
    mock_get_provider.return_value = mock_provider

    price = get_current_price("UNKNOWN", fallback_price=50.0)
    assert price == 50.0


@patch("data.market_data.get_provider")
def test_get_current_price_returns_zero_with_no_fallback(mock_get_provider):
    mock_provider = MagicMock()
    mock_provider.get_latest_quote.side_effect = MarketDataError("no quote available")
    mock_get_provider.return_value = mock_provider

    price = get_current_price("UNKNOWN")
    assert price == 0.0


class TestGetLatestPrices:
    """Tests for get_latest_prices -- the batched multi-symbol quote fetch.
    Routes through ``CompositeProvider.get_quotes_batch`` (one batch request
    per cache miss, the in-process quote TTL cache, and the FMP ->
    yfinance fallback chain) rather than calling ``data.fmp_client.
    batch_quote`` uncached -- the old path cost one live FMP request per tick
    per client on the 1 Hz ``/ws/risk/portfolio`` stream.
    """

    @staticmethod
    def _q(sym, price):
        return Quote(
            symbol=sym, price=price, bid=None, ask=None,
            timestamp=datetime.now(timezone.utc), source="fmp", is_stale=False,
        )

    @patch("data.market_data.get_provider")
    def test_returns_dict_for_all_resolvable_symbols(self, mock_get_provider):
        mock_get_provider.return_value.get_quotes_batch.return_value = {
            "AAPL": self._q("AAPL", 220.50), "MSFT": self._q("MSFT", 410.0),
        }
        prices = get_latest_prices(["AAPL", "MSFT"])
        assert prices == {"AAPL": 220.50, "MSFT": 410.0}
        mock_get_provider.return_value.get_quotes_batch.assert_called_once_with(["AAPL", "MSFT"])

    @patch("data.market_data.get_provider")
    def test_skips_missing_zero_negative_and_nan_prices(self, mock_get_provider):
        mock_get_provider.return_value.get_quotes_batch.return_value = {
            "AAPL": self._q("AAPL", 220.50),
            "TSLA": self._q("TSLA", 0.0),
            "GOOGL": self._q("GOOGL", -5.0),
            "NANCO": self._q("NANCO", float("nan")),
            "NONECO": self._q("NONECO", None),
        }
        prices = get_latest_prices(["AAPL", "MSFT", "TSLA", "GOOGL", "NANCO", "NONECO"])
        assert prices == {"AAPL": 220.50}

    @patch("data.market_data.get_provider")
    def test_degrades_to_empty_dict_on_batch_call_exception(self, mock_get_provider):
        mock_get_provider.return_value.get_quotes_batch.side_effect = RuntimeError("network down")
        assert get_latest_prices(["AAPL", "MSFT"]) == {}

    def test_empty_symbol_list_short_circuits_without_calling_provider(self):
        with patch("data.market_data.get_provider") as mock_get_provider:
            assert get_latest_prices([]) == {}
            mock_get_provider.assert_not_called()

    @patch("data.market_data.get_provider")
    def test_normalizes_whitespace_and_case(self, mock_get_provider):
        mock_get_provider.return_value.get_quotes_batch.return_value = {"AAPL": self._q("AAPL", 100.0)}
        assert get_latest_prices([" aapl ", ""]) == {"AAPL": 100.0}
        mock_get_provider.return_value.get_quotes_batch.assert_called_once_with(["AAPL"])


class TestGetLatestPricesDropsFrozenQuotes:
    """A frozen FMP quote must not be returned as the current price.

    FMP's /quote for ET stopped updating on 2026-10-16 and kept serving that
    price for a month, so paper marking valued the position at it
    (docs/known_issues/fmp_quote_frozen_paper_close_rejected_2026_11_16.md).
    A quote stamped before the most recent completed regular session (less
    FMPPaperBroker's PAPER_FILL_MAX_QUOTE_AGE_SECONDS) is dropped: replaced by
    a fresh yfinance trade when PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED, else
    left out (unknown), never the frozen price.
    """

    @staticmethod
    def _q(sym, price, ts):
        return Quote(symbol=sym, price=price, bid=None, ask=None,
                     timestamp=ts, source="fmp", is_stale=False)

    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch):
        import pilots.price_provider as pp
        from settings import settings as live_settings

        monkeypatch.setattr(live_settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0)
        monkeypatch.setattr(live_settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", False)
        reset = getattr(pp, "_reset_stale_quote_fallback_cache", None)
        if reset is not None:
            reset()
        yield
        if reset is not None:
            reset()

    @patch("data.market_data.get_provider")
    def test_thirty_day_old_quote_is_not_returned(self, mock_get_provider, caplog):
        now = datetime.now(timezone.utc)
        mock_get_provider.return_value.get_quotes_batch.return_value = {
            "ET": self._q("ET", 20.245, now - timedelta(days=30)),
            "AAPL": self._q("AAPL", 220.5, now),
        }
        with caplog.at_level(logging.WARNING, logger="pilots.price_provider"):
            prices = get_latest_prices(["ET", "AAPL"])
        assert "ET" not in prices
        assert prices["AAPL"] == 220.5
        assert "ET" in caplog.text

    @patch("data.market_data.YFinanceProvider.get_latest_trade")
    @patch("data.market_data.get_provider")
    def test_fresh_yfinance_trade_replaces_frozen_quote_when_flag_on(
        self, mock_get_provider, mock_trade, monkeypatch
    ):
        from settings import settings as live_settings

        monkeypatch.setattr(live_settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", True)
        now = datetime.now(timezone.utc)
        mock_get_provider.return_value.get_quotes_batch.return_value = {
            "ET": self._q("ET", 20.245, now - timedelta(days=30)),
        }
        mock_trade.return_value = (19.21, now - timedelta(seconds=60))
        assert get_latest_prices(["ET"]) == {"ET": 19.21}

    @patch("data.market_data.YFinanceProvider.get_latest_trade")
    @patch("data.market_data.get_provider")
    def test_stale_yfinance_trade_is_not_used_either(
        self, mock_get_provider, mock_trade, monkeypatch
    ):
        from settings import settings as live_settings

        monkeypatch.setattr(live_settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", True)
        now = datetime.now(timezone.utc)
        mock_get_provider.return_value.get_quotes_batch.return_value = {
            "ET": self._q("ET", 20.245, now - timedelta(days=30)),
        }
        mock_trade.return_value = (19.21, now - timedelta(hours=2))
        assert get_latest_prices(["ET"]) == {}

    @patch("data.market_data.YFinanceProvider.get_latest_trade")
    @patch("data.market_data.get_provider")
    def test_fallback_is_off_by_default(self, mock_get_provider, mock_trade):
        now = datetime.now(timezone.utc)
        mock_get_provider.return_value.get_quotes_batch.return_value = {
            "ET": self._q("ET", 20.245, now - timedelta(days=30)),
        }
        assert get_latest_prices(["ET"]) == {}
        mock_trade.assert_not_called()

    @pytest.mark.parametrize("now_utc,quote_utc", [
        # Saturday afternoon: Friday's 15:59 ET last trade is current.
        (datetime(2026, 11, 21, 20, 0, tzinfo=timezone.utc),
         datetime(2026, 11, 20, 20, 59, tzinfo=timezone.utc)),
        # Thanksgiving (NYSE closed): Wednesday's close is current.
        (datetime(2026, 11, 26, 17, 0, tzinfo=timezone.utc),
         datetime(2026, 11, 25, 20, 59, tzinfo=timezone.utc)),
        # Saturday after the 13:00 ET half day: Friday's 13:00 trade is current.
        (datetime(2026, 11, 28, 15, 0, tzinfo=timezone.utc),
         datetime(2026, 11, 27, 18, 0, tzinfo=timezone.utc)),
        # Mid-session before today's first trade: yesterday's close is current.
        (datetime(2026, 11, 20, 14, 35, tzinfo=timezone.utc),
         datetime(2026, 11, 19, 20, 59, tzinfo=timezone.utc)),
    ])
    @patch("data.market_data.get_provider")
    def test_last_session_quote_is_kept(self, mock_get_provider, monkeypatch, now_utc, quote_utc):
        import pilots.price_provider as pp

        monkeypatch.setattr(pp, "_now_utc", lambda: now_utc, raising=False)
        mock_get_provider.return_value.get_quotes_batch.return_value = {
            "AAPL": self._q("AAPL", 220.5, quote_utc),
        }
        assert get_latest_prices(["AAPL"]) == {"AAPL": 220.5}

    @patch("data.market_data.get_provider")
    def test_quote_two_sessions_old_is_dropped(self, mock_get_provider, monkeypatch):
        import pilots.price_provider as pp

        # Friday 2026-11-20 15:00 ET: the last completed session is Thursday,
        # so Wednesday's close is stale.
        monkeypatch.setattr(pp, "_now_utc",
                            lambda: datetime(2026, 11, 20, 20, 0, tzinfo=timezone.utc), raising=False)
        mock_get_provider.return_value.get_quotes_batch.return_value = {
            "AAPL": self._q("AAPL", 220.5, datetime(2026, 11, 18, 20, 59, tzinfo=timezone.utc)),
        }
        assert get_latest_prices(["AAPL"]) == {}
