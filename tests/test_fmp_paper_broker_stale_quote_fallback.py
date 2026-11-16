"""tests/test_fmp_paper_broker_stale_quote_fallback.py

settings.PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED (2026-11-16, default False).

FMP's /quote for ET froze at 2026-10-16 while the stock kept trading, so
FMPPaperBroker rejected every hourly close of the open ET paper position as a
~31-day-old quote. With the flag on, a stale (or timestamp-less) FMP quote
falls back to yfinance's latest 1-minute bar -- held to the same
PAPER_FILL_MAX_QUOTE_AGE_SECONDS rule by that bar's own timestamp.

Also covers YFinanceProvider.get_latest_trade(): the real bar timestamp,
honest None on no data.
"""
import asyncio
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from data.market_data import YFinanceProvider
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.fmp_paper_broker import FMPPaperBroker

_LATEST_TRADE = "data.market_data.YFinanceProvider.get_latest_trade"


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0, raising=False)


def _flag(monkeypatch, on: bool):
    monkeypatch.setattr("settings.settings.PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", on, raising=False)


def _intent(coid: str):
    return OrderIntent(
        strategy_id="main_pipeline", symbol="ET", side=OrderSide.BUY, qty=5.0,
        order_type=OrderType.MARKET, client_order_id=coid,
    )


def _fmp(age_seconds=None, price=20.245):
    row = {"symbol": "ET", "price": price, "marketCap": 6.9e10}
    if age_seconds is not None:
        row["timestamp"] = time.time() - age_seconds
    return [row]


def _submit(coid, fmp_rows):
    broker = FMPPaperBroker(db_url="sqlite:///:memory:")
    with patch("data.fmp_client.quote", return_value=fmp_rows):
        return broker, asyncio.run(broker.submit_order(_intent(coid)))


def _trade(age_seconds, price=19.21):
    return price, datetime.now(timezone.utc) - timedelta(seconds=age_seconds)


class TestBrokerFallback:
    def test_default_is_off(self):
        from settings import Settings

        assert Settings.model_fields["PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED"].default is False

    def test_flag_off_stale_fmp_rejected_without_calling_yfinance(self, monkeypatch):
        _flag(monkeypatch, False)
        with patch(_LATEST_TRADE) as latest:
            broker, result = _submit("fb_off", _fmp(age_seconds=31 * 86400))
        assert result.status == OrderStatus.REJECTED
        assert "stale quote" in result.error_message.lower()
        latest.assert_not_called()
        assert broker.store.get_open_positions() == []

    def test_flag_on_fresh_yfinance_trade_fills_at_its_price(self, monkeypatch):
        _flag(monkeypatch, True)
        with patch(_LATEST_TRADE, return_value=_trade(30, price=19.21)):
            broker, result = _submit("fb_fresh", _fmp(age_seconds=31 * 86400))
        assert result.status == OrderStatus.FILLED
        assert result.filled_avg_price == pytest.approx(19.21)
        positions = broker.store.get_open_positions()
        assert len(positions) == 1

    def test_flag_on_missing_fmp_timestamp_also_falls_back(self, monkeypatch):
        _flag(monkeypatch, True)
        with patch(_LATEST_TRADE, return_value=_trade(10, price=19.3)):
            _, result = _submit("fb_nots", _fmp(age_seconds=None))
        assert result.status == OrderStatus.FILLED
        assert result.filled_avg_price == pytest.approx(19.3)

    def test_flag_on_stale_yfinance_trade_still_rejected(self, monkeypatch):
        _flag(monkeypatch, True)
        with patch(_LATEST_TRADE, return_value=_trade(901)):
            broker, result = _submit("fb_stale_yf", _fmp(age_seconds=31 * 86400))
        assert result.status == OrderStatus.REJECTED
        assert broker.store.get_open_positions() == []

    def test_flag_on_no_yfinance_trade_rejected(self, monkeypatch):
        _flag(monkeypatch, True)
        with patch(_LATEST_TRADE, return_value=None):
            _, result = _submit("fb_none", _fmp(age_seconds=31 * 86400))
        assert result.status == OrderStatus.REJECTED

    def test_flag_on_yfinance_error_rejected(self, monkeypatch):
        _flag(monkeypatch, True)
        with patch(_LATEST_TRADE, side_effect=RuntimeError("rate limited")):
            _, result = _submit("fb_err", _fmp(age_seconds=31 * 86400))
        assert result.status == OrderStatus.REJECTED

    def test_flag_on_fresh_fmp_never_consults_yfinance(self, monkeypatch):
        _flag(monkeypatch, True)
        with patch(_LATEST_TRADE) as latest:
            _, result = _submit("fb_fmp_ok", _fmp(age_seconds=5, price=20.0))
        assert result.status == OrderStatus.FILLED
        assert result.filled_avg_price == pytest.approx(20.0)
        latest.assert_not_called()


class TestGetLatestTrade:
    def _ticker(self, df):
        m = MagicMock()
        m.history.return_value = df
        return m

    def test_returns_last_close_with_real_bar_timestamp_in_utc(self):
        idx = pd.DatetimeIndex(
            ["2026-11-16 14:34:00", "2026-11-16 14:35:00"], tz="America/New_York"
        )
        df = pd.DataFrame({"Close": [19.20, 19.21]}, index=idx)
        with patch("yfinance.Ticker", return_value=self._ticker(df)):
            price, ts = YFinanceProvider().get_latest_trade("ET")
        assert price == pytest.approx(19.21)
        assert ts == datetime(2026, 11, 16, 19, 35, tzinfo=timezone.utc)

    def test_tz_naive_index_is_treated_as_utc(self):
        df = pd.DataFrame({"Close": [5.0]}, index=pd.DatetimeIndex(["2026-11-16 19:35:00"]))
        with patch("yfinance.Ticker", return_value=self._ticker(df)):
            _, ts = YFinanceProvider().get_latest_trade("X")
        assert ts == datetime(2026, 11, 16, 19, 35, tzinfo=timezone.utc)

    @pytest.mark.parametrize(
        "df",
        [
            pd.DataFrame(),
            pd.DataFrame({"Close": [float("nan")]}, index=pd.DatetimeIndex(["2026-11-16 19:35"])),
            pd.DataFrame({"Close": [0.0]}, index=pd.DatetimeIndex(["2026-11-16 19:35"])),
        ],
        ids=["empty", "nan", "zero"],
    )
    def test_no_usable_bar_returns_none(self, df):
        with patch("yfinance.Ticker", return_value=self._ticker(df)):
            assert YFinanceProvider().get_latest_trade("X") is None

    def test_yfinance_error_returns_none(self):
        with patch("yfinance.Ticker", side_effect=RuntimeError("boom")):
            assert YFinanceProvider().get_latest_trade("X") is None
