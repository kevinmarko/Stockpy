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


# ---------------------------------------------------------------------------
# Concurrent calls for the same symbols share one fetch
# ---------------------------------------------------------------------------

def test_concurrent_calls_for_the_same_symbols_share_one_fetch(monkeypatch):
    import threading

    import pilots.price_provider as pp_mod

    started, release = threading.Event(), threading.Event()
    fetches = []

    def slow_fetch(symbols):
        fetches.append(list(symbols))
        started.set()
        release.wait(5)
        return {"AAPL": 101.0, "MSFT": 202.0}

    monkeypatch.setattr(pp_mod, "_fetch_latest_prices", slow_fetch)
    results = {}
    leader = threading.Thread(target=lambda: results.__setitem__("a", get_latest_prices(["aapl", "MSFT"])))
    leader.start()
    assert started.wait(5)
    joined = threading.Event()

    class _SignallingEvent(threading.Event):
        def wait(self, timeout=None):
            joined.set()  # the joiner is now waiting on the leader's call
            return super().wait(timeout)

    call = pp_mod._IN_FLIGHT._calls[("AAPL", "MSFT")]
    call.done = _SignallingEvent()
    joiner = threading.Thread(target=lambda: results.__setitem__("b", get_latest_prices(["MSFT", "AAPL"])))
    joiner.start()
    assert joined.wait(5)
    release.set()
    leader.join(5)
    joiner.join(5)

    assert len(fetches) == 1
    assert results["a"] == results["b"] == {"AAPL": 101.0, "MSFT": 202.0}
    assert results["a"] is not results["b"]  # each caller gets its own dict
    assert pp_mod._IN_FLIGHT._calls == {}


def test_nothing_is_kept_after_a_fetch_finishes(monkeypatch):
    import pilots.price_provider as pp_mod

    prices = iter([{"AAPL": 1.0}, {"AAPL": 2.0}])
    monkeypatch.setattr(pp_mod, "_fetch_latest_prices", lambda symbols: next(prices))
    assert get_latest_prices(["AAPL"]) == {"AAPL": 1.0}
    assert get_latest_prices(["AAPL"]) == {"AAPL": 2.0}


def test_a_joiner_fetches_on_its_own_when_the_shared_fetch_fails(monkeypatch):
    import pilots.price_provider as pp_mod

    call = pp_mod._InFlightCall()
    call.done.set()  # finished with no result: the leader's fetch raised
    monkeypatch.setitem(pp_mod._IN_FLIGHT._calls, ("AAPL",), call)
    monkeypatch.setattr(pp_mod, "_fetch_latest_prices", lambda symbols: {"AAPL": 3.0})
    assert get_latest_prices(["AAPL"]) == {"AAPL": 3.0}


def test_a_failed_leader_fetch_raises_and_clears_its_entry(monkeypatch):
    import pilots.price_provider as pp_mod

    def boom(symbols):
        raise RuntimeError("cutoff unreadable")

    monkeypatch.setattr(pp_mod, "_fetch_latest_prices", boom)
    with pytest.raises(RuntimeError):
        get_latest_prices(["AAPL"])
    assert pp_mod._IN_FLIGHT._calls == {}


def test_a_joiner_fetches_on_its_own_when_the_shared_fetch_priced_nothing(monkeypatch):
    """A provider failure comes back as {}: joiners retry rather than share it."""
    import pilots.price_provider as pp_mod

    call = pp_mod._InFlightCall()
    call.result = {}
    call.done.set()
    monkeypatch.setitem(pp_mod._IN_FLIGHT._calls, ("AAPL",), call)
    monkeypatch.setattr(pp_mod, "_fetch_latest_prices", lambda symbols: {"AAPL": 4.0})
    assert get_latest_prices(["AAPL"]) == {"AAPL": 4.0}


# ---------------------------------------------------------------------------
# sw219 (2026-11): the Quick Trade fill quote takes the marking path's
# staleness rule
# ---------------------------------------------------------------------------

class TestGetCheckedQuote:
    @pytest.fixture(autouse=True)
    def _clean(self, monkeypatch):
        import pilots.price_provider as pp
        from settings import settings as live_settings

        monkeypatch.setattr(live_settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0)
        monkeypatch.setattr(live_settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", False)
        pp._reset_stale_quote_fallback_cache()
        yield
        pp._reset_stale_quote_fallback_cache()

    @staticmethod
    def _q(price, ts):
        return Quote(symbol="ET", price=price, bid=None, ask=None,
                     timestamp=ts, source="fmp", is_stale=False)

    @patch("data.market_data.get_provider")
    def test_current_quote_is_returned(self, mock_get_provider):
        from pilots.price_provider import get_checked_quote

        mock_get_provider.return_value.get_latest_quote.return_value = self._q(
            20.0, datetime.now(timezone.utc))
        assert get_checked_quote("et") == (20.0, None)

    @patch("data.market_data.get_provider")
    def test_frozen_quote_is_rejected_with_a_reason(self, mock_get_provider):
        from pilots.price_provider import get_checked_quote

        mock_get_provider.return_value.get_latest_quote.return_value = self._q(
            20.245, datetime.now(timezone.utc) - timedelta(days=30))
        price, reason = get_checked_quote("ET")
        assert price is None
        assert reason is not None and "stale" in reason

    @patch("data.market_data.get_provider")
    def test_undated_quote_is_rejected(self, mock_get_provider):
        from pilots.price_provider import get_checked_quote

        mock_get_provider.return_value.get_latest_quote.return_value = self._q(20.0, None)
        price, reason = get_checked_quote("ET")
        assert price is None and "timestamp" in reason

    @patch("data.market_data.YFinanceProvider.get_latest_trade")
    @patch("data.market_data.get_provider")
    def test_fresh_fallback_trade_is_used_when_enabled(self, mock_get_provider, mock_trade, monkeypatch):
        from pilots.price_provider import get_checked_quote
        from settings import settings as live_settings

        monkeypatch.setattr(live_settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", True)
        now = datetime.now(timezone.utc)
        mock_get_provider.return_value.get_latest_quote.return_value = self._q(20.245, now - timedelta(days=30))
        mock_trade.return_value = (19.21, now - timedelta(seconds=30))
        assert get_checked_quote("ET") == (19.21, None)

    @patch("data.market_data.get_provider")
    def test_provider_failure_is_a_reason_not_a_raise(self, mock_get_provider):
        from pilots.price_provider import get_checked_quote

        mock_get_provider.return_value.get_latest_quote.side_effect = MarketDataError("down")
        price, reason = get_checked_quote("ET")
        assert price is None and "failed" in reason


@patch("data.market_data.get_provider")
def test_quick_trade_rejects_a_frozen_quote_with_the_reason(mock_get_provider, monkeypatch):
    """sw219 end to end: execute_equity_order never fills at a frozen quote."""
    import pilots.price_provider as pp
    from pilots.paper_equity_order import execute_equity_order
    from settings import settings as live_settings

    monkeypatch.setattr(live_settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0)
    monkeypatch.setattr(live_settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", False)
    pp._reset_stale_quote_fallback_cache()
    mock_get_provider.return_value.get_latest_quote.return_value = Quote(
        symbol="ET", price=20.245, bid=None, ask=None,
        timestamp=datetime.now(timezone.utc) - timedelta(days=30), source="fmp", is_stale=False)
    res = execute_equity_order("ET", side="buy", quantity=1)
    pp._reset_stale_quote_fallback_cache()
    assert res["ok"] is False
    assert "stale" in res["message"]


# ---------------------------------------------------------------------------
# 2026-12-04: the joiner's wait scales with the symbol count. This FMP plan has
# no /batch-quote, so a batch is one serial /quote per symbol (~0.42 s each);
# with a flat 30 s wait a joiner gave up while the leader was still priced
# mid-way and re-quoted all 92 open positions (measured at 11:03 ET).
# ---------------------------------------------------------------------------

def test_a_joiner_waits_long_enough_for_a_serial_quote_batch(monkeypatch):
    import threading

    import pilots.price_provider as pp_mod

    symbols = tuple(f"S{i:03d}" for i in range(92))
    waited = []

    class _RecordingEvent(threading.Event):
        def wait(self, timeout=None):
            waited.append(timeout)
            return True

    call = pp_mod._InFlightCall()
    call.done = _RecordingEvent()
    call.result = {s: 1.0 for s in symbols}
    monkeypatch.setitem(pp_mod._IN_FLIGHT._calls, symbols, call)

    def must_not_fetch(_symbols):
        raise AssertionError("the joiner fetched on its own instead of sharing")

    monkeypatch.setattr(pp_mod, "_fetch_latest_prices", must_not_fetch)
    assert get_latest_prices(list(symbols)) == {s: 1.0 for s in symbols}
    # 92 serial quotes at the measured ~0.42 s take ~39 s: the wait must cover it.
    assert waited and waited[0] >= 92 * 0.42 + 10


def test_in_flight_wait_has_a_floor_and_a_cap():
    import pilots.price_provider as pp_mod

    assert pp_mod._in_flight_wait_seconds(0) == pp_mod._IN_FLIGHT_WAIT_SECONDS
    assert pp_mod._in_flight_wait_seconds(1) > pp_mod._IN_FLIGHT_WAIT_SECONDS
    assert pp_mod._in_flight_wait_seconds(10_000) == pp_mod._IN_FLIGHT_WAIT_CAP_SECONDS
