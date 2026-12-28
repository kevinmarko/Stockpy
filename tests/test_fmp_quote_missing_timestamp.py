"""tests/test_fmp_quote_missing_timestamp.py

An FMP ``/quote`` row with no (or an unusable) ``timestamp`` is a quote of
UNKNOWN age (2026-11-21). Until then ``_fmp_quote_timestamp_to_datetime``
stamped it with the fetch time, so it read as fresh downstream. Now:

* ``data/market_data.py::parse_fmp_quote_timestamp`` returns ``(None, reason)``
  and ``FMPProvider`` builds ``Quote(timestamp=None,
  timestamp_unavailable_reason=...)``; a real timestamp is unchanged.
* ``FMPPaperBroker`` treats unknown age exactly like a too-old quote:
  rejected, or (flag on, position-reducing only) priced off a fresh yfinance
  trade. A NaN timestamp used to compute a NaN age that compared as fresh.
* ``pilots/price_provider.get_latest_prices`` drops it like a frozen quote.
* The latency tracker records no fabricated ~0 s sample for it.

Offline: every FMP / yfinance call is patched.
"""
import asyncio
import math
import time
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from data.market_data import FMPProvider, Quote, parse_fmp_quote_timestamp
from execution.broker_base import OrderIntent, OrderSide, OrderStatus, OrderType
from execution.fmp_paper_broker import FMPPaperBroker

_LATEST_TRADE = "data.market_data.YFinanceProvider.get_latest_trade"


def _file_db_url() -> str:
    """File-backed DB: submit_order runs store I/O in a worker thread, and a
    ``:memory:`` SQLite DB is private to each thread's connection."""
    import os
    import tempfile
    return "sqlite:///" + os.path.join(tempfile.mkdtemp(prefix="fmp_paper_"), "paper.db")


@pytest.fixture(autouse=True)
def _max_age(monkeypatch):
    monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 900.0, raising=False)


def _flag(monkeypatch, on: bool):
    monkeypatch.setattr(
        "settings.settings.PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", on, raising=False
    )


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------

class TestParseFmpQuoteTimestamp:
    def test_epoch_seconds_parse_to_utc_aware(self):
        dt, reason = parse_fmp_quote_timestamp(1735689000)
        assert reason is None
        assert dt == datetime.fromtimestamp(1735689000, tz=timezone.utc)
        assert dt.tzinfo is not None

    def test_numeric_string_parses(self):
        dt, reason = parse_fmp_quote_timestamp("1735689000")
        assert reason is None and dt == datetime.fromtimestamp(1735689000, tz=timezone.utc)

    def test_old_timestamp_is_returned_as_is(self):
        """A frozen-but-timestamped quote keeps its real (old) time."""
        dt, reason = parse_fmp_quote_timestamp(1792179325)  # ET, 2026-10-16
        assert reason is None and dt.year == 2026 and dt.month == 10

    @pytest.mark.parametrize(
        "raw, fragment",
        [
            (None, "no timestamp field"),
            ("", "not a number"),
            ("n/a", "not a number"),
            ({"x": 1}, "not a number"),
            (True, "not a number"),
            (float("nan"), "not finite"),
            ("NaN", "not finite"),
            (float("inf"), "not finite"),
            (-float("inf"), "not finite"),
            (1e300, "out of range"),
        ],
    )
    def test_unusable_values_are_unknown_age(self, raw, fragment):
        dt, reason = parse_fmp_quote_timestamp(raw)
        assert dt is None
        assert fragment in reason

    def test_never_returns_fetch_time(self):
        before = datetime.now(timezone.utc) - timedelta(seconds=1)
        for raw in (None, "", float("nan")):
            dt, _ = parse_fmp_quote_timestamp(raw)
            assert dt is None or dt < before


# ---------------------------------------------------------------------------
# FMPProvider
# ---------------------------------------------------------------------------

class TestFmpProviderUnknownAge:
    @pytest.fixture(autouse=True)
    def _age_check_off(self, monkeypatch):
        """These are about how the timestamp is parsed. What the provider does
        with an old or undated quote is in test_fmp_frozen_quote_fallback.py."""
        monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0)

    def _provider(self):
        return FMPProvider(api_key="test-key")

    def test_single_quote_without_timestamp(self):
        with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 100.0}]):
            q = self._provider().get_latest_quote("AAPL")
        assert q.timestamp is None
        assert q.timestamp_unavailable_reason == "FMP quote has no timestamp field"
        assert q.price == pytest.approx(100.0)

    def test_single_quote_nan_timestamp(self):
        rows = [{"symbol": "AAPL", "price": 100.0, "timestamp": float("nan")}]
        with patch("data.fmp_client.quote", return_value=rows):
            q = self._provider().get_latest_quote("AAPL")
        assert q.timestamp is None and "not finite" in q.timestamp_unavailable_reason

    def test_single_quote_with_timestamp_unchanged(self):
        rows = [{"symbol": "AAPL", "price": 100.0, "timestamp": 1735689000}]
        with patch("data.fmp_client.quote", return_value=rows):
            q = self._provider().get_latest_quote("AAPL")
        assert q.timestamp == datetime.fromtimestamp(1735689000, tz=timezone.utc)
        assert q.timestamp_unavailable_reason is None

    def test_is_stale_still_follows_the_realtime_flag(self, monkeypatch):
        """Unknown age does not force ``is_stale`` (kept as the delayed-feed
        flag; advisory conviction reads it -- see the implementation plan)."""
        monkeypatch.setattr("settings.settings.FMP_QUOTES_REALTIME", True, raising=False)
        with patch("data.fmp_client.quote", return_value=[{"symbol": "AAPL", "price": 100.0}]):
            q = self._provider().get_latest_quote("AAPL")
        assert q.is_stale is False and q.timestamp is None

    def test_batch_quotes_mix(self):
        rows = [
            {"symbol": "AAPL", "price": 100.0, "timestamp": 1735689000},
            {"symbol": "MSFT", "price": 200.0},
            {"symbol": "ET", "price": 20.245, "timestamp": "garbage"},
        ]
        with patch("data.fmp_client.is_endpoint_out_of_plan", return_value=False), \
                patch("data.fmp_client.batch_quote", return_value=rows):
            out = self._provider().get_quotes_batch(["AAPL", "MSFT", "ET"])
        assert out["AAPL"].timestamp == datetime.fromtimestamp(1735689000, tz=timezone.utc)
        assert out["AAPL"].timestamp_unavailable_reason is None
        assert out["MSFT"].timestamp is None
        assert out["MSFT"].timestamp_unavailable_reason == "FMP quote has no timestamp field"
        assert out["ET"].timestamp is None and "not a number" in out["ET"].timestamp_unavailable_reason

    def test_quote_positional_construction_still_works(self):
        q = Quote("AAPL", 1.0, math.nan, math.nan, datetime.now(timezone.utc), True, "test")
        assert q.timestamp_unavailable_reason is None


# ---------------------------------------------------------------------------
# Fill path (regression: a timestamp-less quote is never treated as fresh)
# ---------------------------------------------------------------------------

def _intent(coid, side=OrderSide.BUY, qty=5.0):
    return OrderIntent(
        strategy_id="main_pipeline", symbol="ET", side=side, qty=qty,
        order_type=OrderType.MARKET, client_order_id=coid,
    )


def _broker(held_qty=0.0):
    broker = FMPPaperBroker(db_url=_file_db_url())
    if held_qty > 0:
        assert broker.store.apply_fill(
            client_order_id="seed_long", symbol="ET", side="buy", qty=held_qty,
            fill_price=20.0, strategy_id="main_pipeline",
        )
    return broker


def _submit(broker, rows, intent):
    with patch("data.fmp_client.quote", return_value=rows):
        return asyncio.run(broker.submit_order(intent))


_UNKNOWN_AGE_ROWS = [
    pytest.param({}, "no timestamp", id="missing"),
    pytest.param({"timestamp": None}, "no timestamp", id="null"),
    pytest.param({"timestamp": float("nan")}, "age unknown", id="nan"),
    pytest.param({"timestamp": "NaN"}, "age unknown", id="nan-string"),
    pytest.param({"timestamp": float("inf")}, "age unknown", id="inf"),
    pytest.param({"timestamp": -float("inf")}, "age unknown", id="neg-inf"),
    pytest.param({"timestamp": "not-a-time"}, "age unknown", id="garbage"),
    pytest.param({"timestamp": 1e300}, "age unknown", id="out-of-range"),
]


class TestFillPathUnknownAge:
    @pytest.mark.parametrize("extra, fragment", _UNKNOWN_AGE_ROWS)
    def test_entry_is_rejected_flag_off(self, monkeypatch, extra, fragment):
        _flag(monkeypatch, False)
        broker = _broker()
        row = {"symbol": "ET", "price": 20.245, "marketCap": 6.9e10, **extra}
        result = _submit(broker, [row], _intent("unk_entry"))
        assert result.status == OrderStatus.REJECTED
        assert "stale quote" in result.error_message.lower()
        assert fragment in result.error_message
        assert broker.store.get_open_positions() == []

    @pytest.mark.parametrize("extra, fragment", _UNKNOWN_AGE_ROWS)
    def test_entry_is_rejected_even_with_fallback_on(self, monkeypatch, extra, fragment):
        """Entries never take the yfinance fallback, for unknown age as for stale."""
        _flag(monkeypatch, True)
        broker = _broker()
        row = {"symbol": "ET", "price": 20.245, **extra}
        with patch(_LATEST_TRADE) as mock_trade:
            result = _submit(broker, [row], _intent("unk_entry_fb"))
        mock_trade.assert_not_called()
        assert result.status == OrderStatus.REJECTED
        assert broker.store.get_open_positions() == []

    @pytest.mark.parametrize("extra, fragment", _UNKNOWN_AGE_ROWS)
    def test_close_uses_fresh_yfinance_trade_when_flag_on(self, monkeypatch, extra, fragment):
        _flag(monkeypatch, True)
        broker = _broker(held_qty=5.0)
        row = {"symbol": "ET", "price": 20.245, **extra}
        fresh = (19.21, datetime.now(timezone.utc) - timedelta(seconds=20))
        with patch(_LATEST_TRADE, return_value=fresh):
            result = _submit(broker, [row], _intent("unk_close", side=OrderSide.SELL))
        assert result.status == OrderStatus.FILLED
        assert result.filled_avg_price != pytest.approx(20.245)

    @pytest.mark.parametrize("extra, fragment", _UNKNOWN_AGE_ROWS)
    def test_close_rejected_when_flag_off(self, monkeypatch, extra, fragment):
        _flag(monkeypatch, False)
        broker = _broker(held_qty=5.0)
        row = {"symbol": "ET", "price": 20.245, **extra}
        result = _submit(broker, [row], _intent("unk_close_off", side=OrderSide.SELL))
        assert result.status == OrderStatus.REJECTED

    def test_fresh_timestamp_still_fills(self, monkeypatch):
        _flag(monkeypatch, False)
        broker = _broker()
        row = {"symbol": "ET", "price": 20.245, "timestamp": time.time() - 30}
        result = _submit(broker, [row], _intent("fresh"))
        assert result.status == OrderStatus.FILLED
        assert result.filled_avg_price == pytest.approx(20.245, rel=1e-2)

    def test_old_timestamp_message_unchanged(self, monkeypatch):
        _flag(monkeypatch, False)
        broker = _broker()
        row = {"symbol": "ET", "price": 20.245, "timestamp": time.time() - 3600}
        result = _submit(broker, [row], _intent("old"))
        assert result.status == OrderStatus.REJECTED
        assert "s old (max 900s)" in result.error_message

    def test_check_off_still_fills_without_timestamp(self, monkeypatch):
        """PAPER_FILL_MAX_QUOTE_AGE_SECONDS <= 0 turns the check off, as before."""
        monkeypatch.setattr("settings.settings.PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0, raising=False)
        broker = _broker()
        result = _submit(broker, [{"symbol": "ET", "price": 20.245}], _intent("off"))
        assert result.status == OrderStatus.FILLED


# ---------------------------------------------------------------------------
# Paper marking
# ---------------------------------------------------------------------------

class TestMarkingUnknownAge:
    def _quotes(self):
        now = datetime.now(timezone.utc)
        return {
            "AAPL": Quote("AAPL", 150.0, math.nan, math.nan, now, False, "fmp"),
            "ET": Quote(
                "ET", 20.245, math.nan, math.nan, None, False, "fmp",
                timestamp_unavailable_reason="FMP quote has no timestamp field",
            ),
        }

    def _run(self, monkeypatch, *, flag, trade=None):
        from pilots import price_provider

        price_provider._reset_stale_quote_fallback_cache()
        _flag(monkeypatch, flag)
        provider = MagicMock()
        provider.get_quotes_batch.return_value = self._quotes()
        cutoff = datetime.now(timezone.utc) - timedelta(days=1)
        with patch("data.market_data.get_provider", return_value=provider), \
                patch.object(price_provider, "_stale_quote_cutoff", return_value=cutoff), \
                patch(_LATEST_TRADE, return_value=trade):
            out = price_provider.get_latest_prices(["AAPL", "ET"])
        price_provider._reset_stale_quote_fallback_cache()
        return out

    def test_unknown_age_is_dropped_flag_off(self, monkeypatch):
        out = self._run(monkeypatch, flag=False)
        assert out == {"AAPL": 150.0}

    def test_unknown_age_uses_fresh_yfinance_when_flag_on(self, monkeypatch):
        trade = (19.21, datetime.now(timezone.utc) - timedelta(seconds=20))
        out = self._run(monkeypatch, flag=True, trade=trade)
        assert out["ET"] == pytest.approx(19.21)
        assert out["AAPL"] == 150.0

    def test_staleness_reason_names_unknown_age(self):
        from pilots.price_provider import _quote_staleness

        reason = _quote_staleness(self._quotes()["ET"], datetime.now(timezone.utc))
        assert reason == "quote age unknown (FMP quote has no timestamp field)"


# ---------------------------------------------------------------------------
# Latency tracker
# ---------------------------------------------------------------------------

def test_latency_tracker_skips_unknown_age():
    import market_data_latency

    with patch.object(market_data_latency, "_RING") as ring:
        market_data_latency.record_quote_latency("ET", "fmp", None, False)
    ring.record.assert_not_called()
