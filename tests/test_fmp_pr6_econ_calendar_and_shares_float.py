"""FMP PR 6 part D: downloads nothing uses are removed, and slow data is asked for slowly.

* ``/economic-calendar``: the in-process cache is 12 h (was 1 h = one ~95 KB
  request per hourly cycle for a "next high-impact US event" column that does
  not change intraday).
* ``/shares-float``: ``FMPProvider.get_fundamentals`` no longer requests it. Its
  only product, ``sharesOutstanding``, is read by nothing on the FMP path.
"""
from __future__ import annotations

import math
from unittest.mock import patch

import pytest

import data.fmp_feeds_market as feeds
import data.market_data as md
from data import fmp_client
from settings import settings


class TestEconCalendarCache:
    def test_two_calls_two_hours_apart_make_one_request(self, monkeypatch):
        feeds.reset_econ_calendar_cache()
        clock = [1000.0]
        monkeypatch.setattr(feeds, "_econ_cache_clock", lambda: clock[0], raising=False)
        rows = [{"event": "CPI", "date": "2026-12-10", "impact": "High", "country": "US"}]
        with patch("data.fmp_client.economics_calendar", return_value=rows) as api:
            feeds.fetch_economics_calendar(from_date="2026-12-01", to_date="2026-01-30", country="US")
            clock[0] += 2 * 3600
            feeds.fetch_economics_calendar(from_date="2026-12-01", to_date="2026-01-30", country="US")
            assert api.call_count == 1
            clock[0] += 11 * 3600  # 13 h after the first fetch
            feeds.fetch_economics_calendar(from_date="2026-12-01", to_date="2026-01-30", country="US")
            assert api.call_count == 2
        feeds.reset_econ_calendar_cache()

    def test_a_new_day_is_a_new_key(self, monkeypatch):
        feeds.reset_econ_calendar_cache()
        rows = [{"event": "CPI", "date": "2026-12-10", "impact": "High", "country": "US"}]
        with patch("data.fmp_client.economics_calendar", return_value=rows) as api:
            feeds.fetch_economics_calendar(from_date="2026-12-01", country="US")
            feeds.fetch_economics_calendar(from_date="2026-12-02", country="US")
            assert api.call_count == 2
        feeds.reset_econ_calendar_cache()

    def test_ttl_is_twelve_hours(self):
        assert feeds._ECON_CALENDAR_CACHE_TTL_SECONDS == 12 * 3600


@pytest.fixture
def fmp(monkeypatch):
    calls: list = []
    payloads = {
        "quote": [{"price": 100.0, "marketCap": 2_000_000.0}],
        "profile": [{"companyName": "Apple", "sector": "Technology", "marketCap": 1_500_000.0}],
        "key_metrics_ttm": [{"returnOnEquityTTM": 0.2}],
        "ratios_ttm": [{"priceToEarningsRatioTTM": 20.0, "netIncomePerShareTTM": 5.0}],
        "dividends": [],
        "shares_float": [{"outstandingShares": 100_000.0}],
    }

    def _make(name):
        def _fn(symbol, **kw):
            calls.append(name)
            return payloads[name]
        return _fn

    for name in payloads:
        monkeypatch.setattr(fmp_client, name, _make(name))
    monkeypatch.setattr(md.FMPProvider, "_compute_beta", lambda self, s: float("nan"))
    monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 86_400)
    return calls


class TestSharesFloatNoLongerDownloaded:
    def test_get_fundamentals_never_requests_shares_float(self, fmp):
        out = md.FMPProvider(api_key="k").get_fundamentals("AAPL")
        assert out and out["shortName"] == "Apple"
        assert "shares_float" not in fmp and "profile" in fmp
        # the unread product degrades to an honest NaN, never a fabricated count
        assert math.isnan(out["sharesOutstanding"])

    def test_it_is_not_a_static_cache_endpoint(self):
        assert "shares_float" not in md._FMP_STATIC_ENDPOINTS

    def test_the_crosscheck_and_validation_callers_keep_their_own_wrapper(self):
        assert callable(fmp_client.shares_float)
