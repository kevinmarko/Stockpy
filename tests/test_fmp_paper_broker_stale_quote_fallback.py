"""tests/test_fmp_paper_broker_stale_quote_fallback.py

settings.PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED (2026-11-16, default False).

FMP's /quote for ET froze at 2026-10-16 while the stock kept trading, so
FMPPaperBroker rejected every hourly close of the open ET paper position as a
~31-day-old quote. With the flag on, a stale (or timestamp-less) FMP quote
falls back to yfinance's latest 1-minute bar -- held to the same
PAPER_FILL_MAX_QUOTE_AGE_SECONDS rule by that bar's own timestamp.

The fallback applies ONLY to position-reducing orders (a SELL of a held long,
a BUY covering a held short). An entry BUY was sized and risk-gated on the
frozen FMP price, so it keeps the stale-quote rejection (2026-11-17).

Also covers YFinanceProvider.get_latest_trade(): the real bar timestamp,
honest None on no data, and None when Yahoo's period="1d" hands back the
previous session's bars (before the open, weekends): only a bar dated today in
US/Eastern counts (2026-11-17).
"""
import asyncio
import os
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from data.market_data import YFinanceProvider
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.fmp_paper_broker import FMPPaperBroker

_LATEST_TRADE = "data.market_data.YFinanceProvider.get_latest_trade"
# A moment in the 2026-11-16 US/Eastern session the fixture bars below are from.
_SAME_SESSION_NOW = datetime(2026, 11, 16, 20, 0, tzinfo=timezone.utc)


def _db_url() -> str:
    """File-backed DB: submit_order now runs store I/O in a worker thread, and a
    ``:memory:`` SQLite DB is private to each thread's connection."""
    import tempfile
    return "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="fmp_paper_"), "paper.db")


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0, raising=False)


def _flag(monkeypatch, on: bool):
    monkeypatch.setattr("settings.settings.PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", on, raising=False)


def _intent(coid: str, side=OrderSide.SELL, qty=5.0, strategy_id="main_pipeline"):
    return OrderIntent(
        strategy_id=strategy_id, symbol="ET", side=side, qty=qty,
        order_type=OrderType.MARKET, client_order_id=coid,
    )


def _fmp(age_seconds=None, price=20.245):
    row = {"symbol": "ET", "price": price, "marketCap": 6.9e10}
    if age_seconds is not None:
        row["timestamp"] = time.time() - age_seconds
    return [row]


def _broker(held_qty=5.0, strategy_id="main_pipeline"):
    """A fresh in-memory paper broker holding ``held_qty`` ET (long > 0)."""
    broker = FMPPaperBroker(db_url=_db_url())
    if held_qty > 0:
        assert broker.store.apply_fill(
            client_order_id="seed_long", symbol="ET", side="buy", qty=held_qty,
            fill_price=20.0, strategy_id=strategy_id,
        )
    elif held_qty < 0:
        # Seed a short directly: single-leg equity fills never open one.
        from data.paper_account_store import PaperPosition
        from db_config import session_scope

        with session_scope(broker.store.Session) as session:
            session.add(PaperPosition(
                symbol="ET", strategy_id=strategy_id, qty=held_qty, avg_entry_price=20.0,
            ))
    return broker


def _submit(coid, fmp_rows, *, side=OrderSide.SELL, qty=5.0, held_qty=5.0, broker=None):
    broker = broker or _broker(held_qty)
    with patch("data.fmp_client.quote", return_value=fmp_rows):
        return broker, asyncio.run(broker.submit_order(_intent(coid, side=side, qty=qty)))


def _et_qty(broker, strategy_id="main_pipeline"):
    from data.paper_account_store import PaperPosition
    from db_config import session_scope

    with session_scope(broker.store.Session) as session:
        row = session.query(PaperPosition.qty).filter_by(symbol="ET", strategy_id=strategy_id).first()
    return float(row[0]) if row else 0.0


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
        assert _et_qty(broker) == pytest.approx(5.0)

    def test_flag_on_fresh_yfinance_trade_fills_close_at_its_price(self, monkeypatch):
        _flag(monkeypatch, True)
        with patch(_LATEST_TRADE, return_value=_trade(30, price=19.21)):
            broker, result = _submit("fb_fresh", _fmp(age_seconds=31 * 86400))
        assert result.status == OrderStatus.FILLED
        assert result.filled_avg_price == pytest.approx(19.21)
        assert _et_qty(broker) == pytest.approx(0.0)

    def test_flag_on_partial_close_falls_back(self, monkeypatch):
        _flag(monkeypatch, True)
        with patch(_LATEST_TRADE, return_value=_trade(30, price=19.21)):
            broker, result = _submit("fb_trim", _fmp(age_seconds=31 * 86400), qty=2.0)
        assert result.status == OrderStatus.FILLED
        assert _et_qty(broker) == pytest.approx(3.0)

    def test_flag_on_entry_buy_never_falls_back(self, monkeypatch):
        """An entry was sized on the frozen FMP price: no live-price fill."""
        _flag(monkeypatch, True)
        with patch(_LATEST_TRADE, return_value=_trade(30, price=19.21)) as latest:
            broker, result = _submit(
                "fb_entry", _fmp(age_seconds=31 * 86400), side=OrderSide.BUY, held_qty=0.0,
            )
        assert result.status == OrderStatus.REJECTED
        assert "stale quote" in result.error_message.lower()
        latest.assert_not_called()
        assert broker.store.get_open_positions() == []

    def test_flag_on_add_to_long_buy_never_falls_back(self, monkeypatch):
        _flag(monkeypatch, True)
        with patch(_LATEST_TRADE, return_value=_trade(30)) as latest:
            broker, result = _submit(
                "fb_add", _fmp(age_seconds=31 * 86400), side=OrderSide.BUY, held_qty=5.0,
            )
        assert result.status == OrderStatus.REJECTED
        latest.assert_not_called()
        assert _et_qty(broker) == pytest.approx(5.0)

    def test_flag_on_sell_beyond_held_long_never_falls_back(self, monkeypatch):
        _flag(monkeypatch, True)
        with patch(_LATEST_TRADE, return_value=_trade(30)) as latest:
            broker, result = _submit("fb_over", _fmp(age_seconds=31 * 86400), qty=6.0)
        assert result.status == OrderStatus.REJECTED
        latest.assert_not_called()
        assert _et_qty(broker) == pytest.approx(5.0)

    def test_flag_on_sell_of_other_strategys_long_never_falls_back(self, monkeypatch):
        """The fill books against (symbol, strategy_id): a Quick Trade long
        is not a main_pipeline position to reduce."""
        _flag(monkeypatch, True)
        broker = _broker(held_qty=5.0, strategy_id="Manual Trade")
        with patch(_LATEST_TRADE, return_value=_trade(30)) as latest:
            _, result = _submit("fb_other", _fmp(age_seconds=31 * 86400), broker=broker)
        assert result.status == OrderStatus.REJECTED
        latest.assert_not_called()

    def test_flag_on_buy_covering_held_short_falls_back(self, monkeypatch):
        _flag(monkeypatch, True)
        broker = _broker(held_qty=-5.0)
        with patch(_LATEST_TRADE, return_value=_trade(30, price=19.21)):
            _, result = _submit(
                "fb_cover", _fmp(age_seconds=31 * 86400), side=OrderSide.BUY, broker=broker,
            )
        assert result.status == OrderStatus.FILLED
        assert result.filled_avg_price == pytest.approx(19.21)
        assert _et_qty(broker) == pytest.approx(0.0)

    def test_flag_on_buy_flipping_short_to_long_never_falls_back(self, monkeypatch):
        _flag(monkeypatch, True)
        broker = _broker(held_qty=-5.0)
        with patch(_LATEST_TRADE, return_value=_trade(30)) as latest:
            _, result = _submit(
                "fb_flip", _fmp(age_seconds=31 * 86400), side=OrderSide.BUY, qty=8.0, broker=broker,
            )
        assert result.status == OrderStatus.REJECTED
        latest.assert_not_called()
        assert _et_qty(broker) == pytest.approx(-5.0)

    def test_position_lookup_error_fails_closed(self, monkeypatch):
        _flag(monkeypatch, True)
        broker = _broker(held_qty=5.0)
        monkeypatch.setattr(broker.store, "Session", None)
        with patch(_LATEST_TRADE) as latest:
            assert broker._reduces_existing_position(_intent("x")) is False
        latest.assert_not_called()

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
        assert _et_qty(broker) == pytest.approx(5.0)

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
            _, result = _submit(
                "fb_fmp_ok", _fmp(age_seconds=5, price=20.0), side=OrderSide.BUY, held_qty=0.0,
            )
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
            price, ts = YFinanceProvider().get_latest_trade("ET", now=_SAME_SESSION_NOW)
        assert price == pytest.approx(19.21)
        assert ts == datetime(2026, 11, 16, 19, 35, tzinfo=timezone.utc)

    def test_tz_naive_index_is_treated_as_utc(self):
        df = pd.DataFrame({"Close": [5.0]}, index=pd.DatetimeIndex(["2026-11-16 19:35:00"]))
        with patch("yfinance.Ticker", return_value=self._ticker(df)):
            _, ts = YFinanceProvider().get_latest_trade("X", now=_SAME_SESSION_NOW)
        assert ts == datetime(2026, 11, 16, 19, 35, tzinfo=timezone.utc)

    def test_previous_session_bar_before_the_open_returns_none(self):
        # Yahoo's period="1d" before the open returns YESTERDAY's session: the
        # last bar (16:00 ET on 11-16) must not come back as "today's trade".
        idx = pd.DatetimeIndex(
            ["2026-11-16 15:58:00", "2026-11-16 15:59:00"], tz="America/New_York"
        )
        df = pd.DataFrame({"Close": [19.20, 19.21]}, index=idx)
        before_open = datetime(2026, 11, 17, 13, 0, tzinfo=timezone.utc)  # 08:00 ET 11-17
        with patch("yfinance.Ticker", return_value=self._ticker(df)):
            assert YFinanceProvider().get_latest_trade("ET", now=before_open) is None

    def test_weekend_returns_friday_session_as_none(self):
        idx = pd.DatetimeIndex(["2026-11-13 15:59:00"], tz="America/New_York")  # Friday
        df = pd.DataFrame({"Close": [19.21]}, index=idx)
        saturday = datetime(2026, 11, 14, 15, 0, tzinfo=timezone.utc)
        with patch("yfinance.Ticker", return_value=self._ticker(df)):
            assert YFinanceProvider().get_latest_trade("ET", now=saturday) is None

    def test_today_is_the_us_eastern_date_not_the_utc_date(self):
        # 2026-11-16 19:59 ET is 2026-11-17 00:59 UTC: still the 11-16 ET session.
        idx = pd.DatetimeIndex(["2026-11-16 19:59:00"], tz="America/New_York")
        df = pd.DataFrame({"Close": [19.21]}, index=idx)
        after_utc_midnight = datetime(2026, 11, 17, 1, 0, tzinfo=timezone.utc)
        with patch("yfinance.Ticker", return_value=self._ticker(df)):
            out = YFinanceProvider().get_latest_trade("ET", now=after_utc_midnight)
        assert out is not None and out[0] == pytest.approx(19.21)

    def test_default_now_is_the_current_time(self):
        # No `now`: a bar stamped a minute ago is today's, one from 3 days ago is not.
        fresh = pd.Timestamp.now(tz="UTC").floor("min") - pd.Timedelta(minutes=1)
        df = pd.DataFrame({"Close": [7.0]}, index=pd.DatetimeIndex([fresh]))
        with patch("yfinance.Ticker", return_value=self._ticker(df)):
            # A bar a minute old can straddle US/Eastern midnight only in that minute.
            out = YFinanceProvider().get_latest_trade("X")
        if fresh.tz_convert("America/New_York").date() == pd.Timestamp.now(
            tz="America/New_York"
        ).date():
            assert out is not None and out[0] == pytest.approx(7.0)
        old = pd.DataFrame({"Close": [7.0]}, index=pd.DatetimeIndex([fresh - pd.Timedelta(days=3)]))
        with patch("yfinance.Ticker", return_value=self._ticker(old)):
            assert YFinanceProvider().get_latest_trade("X") is None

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
