"""On-disk fundamentals cache (review 2026-11-23).

Every daemon restart used to re-fetch every symbol's fundamentals (~2 min of
serialized FMP calls in the first cycle). Positive payloads now also go to
LOCAL_DATA_ROOT/cache/fundamentals (redirected per test by the root conftest),
so a fresh provider in a new process reads them back within the TTL.
"""
from __future__ import annotations

import json
import time

import pandas as pd
import pytest

import data.market_data as md
from settings import settings


class _CountingProvider:
    """Stands in for the fundamentals backend; counts live fetches."""

    def __init__(self, payload):
        self.payload = payload
        self.calls = 0

    def get_fundamentals(self, symbol):
        self.calls += 1
        return dict(self.payload)


class _TestComposite(md.CompositeProvider):
    """CompositeProvider whose fundamentals backend is a test double."""

    _backend = None

    @property
    def _effective_fundamentals_provider(self):
        return self._backend

    @property
    def source_name(self):
        return "test"


def _composite(backend):
    cp = _TestComposite.__new__(_TestComposite)
    cp._backend = backend
    return cp


@pytest.fixture
def ttl(monkeypatch):
    monkeypatch.setattr(settings, "FUNDAMENTALS_CACHE_TTL_SECONDS", 3600)
    return 3600


def test_a_new_process_reads_fundamentals_from_disk(ttl):
    divs = pd.Series([0.5, 0.52], index=pd.to_datetime(["2026-05-01", "2026-08-01"]))
    payload = {"trailingPE": 12.5, "sector": "Financial Services", "_dividends_series": divs,
               "forwardPE": float("nan")}
    first = _CountingProvider(payload)
    _composite(first).get_fundamentals("jpm")
    assert first.calls == 1

    second = _CountingProvider({"trailingPE": 99.0})  # a "new process"
    got = _composite(second).get_fundamentals("JPM")
    assert second.calls == 0
    assert got["trailingPE"] == 12.5 and got["sector"] == "Financial Services"
    pd.testing.assert_series_equal(got["_dividends_series"], divs, check_freq=False,
                                   check_names=False)
    assert got["forwardPE"] != got["forwardPE"]  # NaN survives as NaN, never 0


def test_expired_entry_is_refetched(ttl, monkeypatch):
    _composite(_CountingProvider({"trailingPE": 1.0})).get_fundamentals("AAPL")
    path = md._fund_disk_file("AAPL")
    doc = json.loads(path.read_text())
    doc["saved_at"] = time.time() - ttl - 5
    path.write_text(json.dumps(doc))
    fresh = _CountingProvider({"trailingPE": 2.0})
    assert _composite(fresh).get_fundamentals("AAPL")["trailingPE"] == 2.0
    assert fresh.calls == 1


def test_empty_result_is_never_written_to_disk(ttl, monkeypatch):
    # An empty primary falls back to raw yfinance .info: keep that offline.
    monkeypatch.setattr(md.YFinanceProvider, "get_fundamentals", lambda self, s: {})
    _composite(_CountingProvider({})).get_fundamentals("NODATA")
    assert not md._fund_disk_file("NODATA").exists()


def test_payload_json_cannot_hold_is_not_persisted(ttl):
    _composite(_CountingProvider({"odd": object()})).get_fundamentals("ODD")
    assert not md._fund_disk_file("ODD").exists()


def test_corrupt_file_is_a_cache_miss(ttl):
    path = md._fund_disk_file("BAD")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json")
    fresh = _CountingProvider({"trailingPE": 3.0})
    assert _composite(fresh).get_fundamentals("BAD")["trailingPE"] == 3.0
    assert fresh.calls == 1


def test_clear_fundamentals_cache_also_clears_disk(ttl):
    cp = _composite(_CountingProvider({"trailingPE": 1.0}))
    cp.get_fundamentals("MSFT")
    assert md._fund_disk_file("MSFT").exists()
    cp.clear_fundamentals_cache()
    assert not md._fund_disk_file("MSFT").exists()
