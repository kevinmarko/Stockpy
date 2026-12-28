"""Regression tests: a yfinance quote with no usable price is an error, never a cached Quote.

Write-up: ``docs/known_issues/yfinance_quote_nan_price_cached_2026_11.md`` (backlog B7 follow-up).

``YFinanceProvider.get_latest_quote`` computed ``float(last_price or previous_close or nan)``:

- with no usable price it returned a ``Quote`` with ``price=NaN``, breaking the ``Quote.price``
  contract (bid/ask may be NaN, price may not). ``CompositeProvider`` cached it for its TTL and
  the FMP chain counted it as a successful serve;
- a negative price passed straight through;
- a NaN ``last_price`` is truthy, so it shadowed a valid ``previous_close``.

Now each candidate goes through ``_usable_price`` (FMP's rule) and no usable price raises
``MarketDataError``.

The live-execution MCP tool (``broker_live_execution_mcp.confirm_live_trade``) used to leave a failed
quote out of ``RiskContext.current_prices``. ``PreTradeRiskGate``'s position-size check PASSES on a
missing price but FAILS CLOSED for a risk-increasing BUY on a NaN one, so it now records NaN. That keeps
the NaN-quote case blocked as before, and makes an outage block too (stricter, never looser).

Offline: yfinance and the broker are mocked.
"""
from __future__ import annotations

import json
import math
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from data.market_data import CompositeProvider, MarketDataError, YFinanceProvider
from settings import settings


class _FakeFastInfo:
    """Attribute-only, like yfinance's FastInfo for these snake_case names."""

    def __init__(self, last_price=None, previous_close=None):
        self.last_price = last_price
        self.previous_close = previous_close
        self.bid = None
        self.ask = None


def _yf_quote(fast_info):
    ticker = MagicMock()
    ticker.fast_info = fast_info
    with patch("yfinance.Ticker", return_value=ticker):
        return YFinanceProvider().get_latest_quote("AAPL")


class TestYFinanceQuoteUsablePrice:
    @pytest.mark.parametrize("last,prev", [
        (None, None),
        (float("nan"), None),
        (float("nan"), float("nan")),
        (-5.0, None),
        (0.0, -1.0),
        (float("inf"), None),
    ])
    def test_no_usable_price_raises(self, last, prev):
        with pytest.raises(MarketDataError, match="no usable price"):
            _yf_quote(_FakeFastInfo(last_price=last, previous_close=prev))

    def test_nan_last_price_falls_back_to_valid_previous_close(self):
        """`NaN or 142.0` is NaN in Python: the old code never reached the
        valid previous close."""
        q = _yf_quote(_FakeFastInfo(last_price=float("nan"), previous_close=142.0))
        assert q.price == pytest.approx(142.0)

    def test_valid_last_price_is_unchanged(self):
        q = _yf_quote(_FakeFastInfo(last_price=187.25, previous_close=180.0))
        assert q.price == pytest.approx(187.25)
        assert q.source == "yfinance"
        assert math.isnan(q.bid) and math.isnan(q.ask)

    @pytest.mark.parametrize("last,expected", [
        (None, True), (float("nan"), True), (0.0, True), (187.25, False),
    ])
    def test_only_the_previous_close_fallback_is_flagged(self, last, expected):
        """The advisory reads the flag: a previous close is not a live price."""
        q = _yf_quote(_FakeFastInfo(last_price=last, previous_close=142.0))
        assert q.from_previous_close is expected
        assert q.is_stale is True  # displays keep the price, marked stale


class TestCompositeNeverCachesAnUnusableYFinanceQuote:
    def test_yfinance_only_path_raises_and_caches_nothing(self):
        calls = []

        def _ticker(symbol):
            calls.append(symbol)
            t = MagicMock()
            t.fast_info = _FakeFastInfo(last_price=None, previous_close=None)
            return t

        with patch.multiple("settings.settings", MARKET_DATA_PROVIDER="yfinance"), \
             patch("yfinance.Ticker", side_effect=_ticker):
            cp = CompositeProvider()
            with pytest.raises(MarketDataError):
                cp.get_latest_quote("AAPL")
            assert cp._cache.get("AAPL") is None
            with pytest.raises(MarketDataError):
                cp.get_latest_quote("AAPL")
        assert calls == ["AAPL", "AAPL"]  # not pinned for the TTL

    def test_fmp_chain_with_unusable_fallback_raises_and_caches_nothing(self, monkeypatch):
        monkeypatch.setattr(
            "data.fmp_client.quote",
            lambda symbol: [{"symbol": "AAPL", "price": 0, "timestamp": 1700000000}],
        )
        fmp_settings = dict(
            MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="test-key", FMP_FALLBACK_ENABLED=True,
            FMP_QUOTES_ENABLED=True, FMP_BARS_ENABLED=True, FUNDAMENTALS_SOURCE="yahoo",
        )
        ticker = MagicMock()
        ticker.fast_info = _FakeFastInfo(last_price=float("nan"), previous_close=None)
        with patch.multiple("settings.settings", **fmp_settings), \
             patch("yfinance.Ticker", return_value=ticker):
            cp = CompositeProvider()
            with pytest.raises(MarketDataError, match="All quote providers"):
                cp.get_latest_quote("AAPL")
            assert cp._cache.get("AAPL") is None


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture
def live_trade_db(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "DATABASE_URL", f"sqlite:///{tmp_path / 'live_trade_proposals.db'}")
    monkeypatch.setattr(settings, "LIVE_TRADE_EXECUTION_ENABLED", True)
    from broker_live_execution_mcp import _rate_limiter
    _rate_limiter.tokens = _rate_limiter.capacity
    from execution.live_trade_proposals_store import LiveTradeProposalStore
    return LiveTradeProposalStore(db_url=settings.DATABASE_URL)


@pytest.mark.anyio
async def test_live_buy_with_no_usable_quote_is_blocked_by_the_risk_gate(live_trade_db):
    """Same set-up as test_broker_live_execution_mcp's within-limits BUY,
    which executes, except the quote fetch raises. With the price left out the
    position-size check skipped and the BUY went to the broker; recorded as NaN
    it fails closed."""
    from broker_live_execution_mcp import confirm_live_trade
    from execution.broker_base import AccountSnapshot

    token = live_trade_db.create_proposal(symbol="AAPL", side="buy", qty=1.0, order_type="market")
    live_trade_db.approve_proposal(token)

    broker = AsyncMock()
    broker.get_open_positions.return_value = []
    broker.get_account.return_value = AccountSnapshot(
        equity=1_000_000.0, cash=1_000_000.0, buying_power=1_000_000.0,
    )
    broker.submit_order = AsyncMock(
        side_effect=AssertionError("broker.submit_order must not be reached"),
    )

    with patch("broker_live_execution_mcp._get_broker", return_value=broker), \
         patch("data.market_data.get_provider") as get_provider, \
         patch.object(settings, "RISK_GATE_ENFORCE_MARKET_HOURS", False):
        get_provider.return_value.get_latest_quote.side_effect = MarketDataError("no usable price")
        data = json.loads(await confirm_live_trade(token))

    assert data["status"] == "error"
    assert "max_position_size" in data["message"]
    broker.submit_order.assert_not_awaited()
