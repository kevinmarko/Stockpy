"""Audit group E, w336: an FMP outage must not be cached as a fundamentals hit.

Bug: with FMP down, every ``_safe`` fetch in ``FMPProvider.get_fundamentals``
returned None, but ``map_fundamentals`` still built a non-empty dict
(``shortName``, ``sector`` 'N/A', NaN metrics, ``_source``). The chain's
``if fund:`` accepted it, so the Yahoo fallback was never tried; the shell was
cached under the long positive TTL, written to the on-disk cache, and upserted
into ``fundamentals_history`` (which guarded only ``if not raw``).
"""
from __future__ import annotations

import math
import sqlite3
from contextlib import closing
from unittest.mock import patch

import pytest

import data.market_data as md
from data.fmp_client import FMPUnavailable
from data.historical_store import HistoricalStore
from settings import settings

_NAN = float("nan")
_SHELL = {"shortName": "ACME", "sector": "N/A", "trailingPE": _NAN, "marketCap": _NAN,
          "beta": _NAN, "_source": "fmp"}


def _raise(*_a, **_kw):
    raise FMPUnavailable("down")


def _fmp_outage():
    """Patch every FMP endpoint FMPProvider.get_fundamentals reads to fail."""
    return [
        patch("data.fmp_client.quote", side_effect=_raise),
        patch("data.fmp_client.profile", side_effect=_raise),
        patch("data.fmp_client.key_metrics_ttm", side_effect=_raise),
        patch("data.fmp_client.ratios_ttm", side_effect=_raise),
        patch("data.fmp_client.income_statement_ttm", side_effect=_raise),
        patch("data.fmp_client.dividends", side_effect=_raise),
        patch("data.fmp_client.shares_float", side_effect=_raise),
        patch("data.fmp_client.historical_eod", side_effect=_raise),
    ]


class _Fallback:
    def __init__(self, source, payload):
        self.SOURCE = source
        self.payload = payload
        self.calls = 0

    def get_fundamentals(self, symbol):
        self.calls += 1
        return dict(self.payload)


class _FMPChainComposite(md.CompositeProvider):
    """CompositeProvider whose fundamentals backend is a real FMPProvider and
    whose fallbacks are test doubles (no network)."""

    @property
    def _effective_fundamentals_provider(self):
        return self._fundamentals_provider


def _composite(fmp, fallbacks):
    cp = _FMPChainComposite.__new__(_FMPChainComposite)
    cp._fundamentals_provider = fmp
    cp._fundamentals_fallbacks = list(fallbacks)
    return cp


@pytest.fixture
def fmp_provider(monkeypatch):
    monkeypatch.setattr(settings, "FMP_QUOTES_REALTIME", False)
    monkeypatch.setattr(settings, "FMP_FALLBACK_ENABLED", True)
    monkeypatch.setattr(settings, "FUNDAMENTALS_CACHE_TTL_SECONDS", 3600)
    monkeypatch.setattr(settings, "FUNDAMENTALS_NEG_CACHE_TTL_SECONDS", 900)
    return md.FMPProvider(api_key="abc123")


def _with(patches, fn):
    for p in patches:
        p.start()
    try:
        return fn()
    finally:
        for p in reversed(patches):
            p.stop()


def test_fmp_outage_returns_empty_not_an_all_nan_shell(fmp_provider):
    assert _with(_fmp_outage(), lambda: fmp_provider.get_fundamentals("ACME")) == {}


def test_fmp_outage_falls_back_to_yahoo_and_is_not_disk_cached_as_fmp(fmp_provider):
    yahoo = _Fallback("yahoo_computed", {"trailingPE": 18.0, "sector": "Industrials"})
    yfin = _Fallback("yfinance", {"trailingPE": 99.0})
    cp = _composite(fmp_provider, [yahoo, yfin])

    got = _with(_fmp_outage(), lambda: cp.get_fundamentals("ACME"))

    assert yahoo.calls == 1
    assert yfin.calls == 0
    assert got["_source"] == "yahoo_computed"
    assert got["trailingPE"] == 18.0


def test_every_provider_down_is_a_negative_entry_and_never_hits_disk(fmp_provider):
    shell_yahoo = _Fallback("yahoo_computed", {"shortName": "ACME", "trailingPE": _NAN})
    empty_yf = _Fallback("yfinance", {})
    cp = _composite(fmp_provider, [shell_yahoo, empty_yf])

    got = _with(_fmp_outage(), lambda: cp.get_fundamentals("ACME"))

    assert got == {}
    assert shell_yahoo.calls == 1 and empty_yf.calls == 1
    assert not md._fund_disk_file("ACME").exists()


def test_all_nan_payload_is_never_written_to_the_disk_cache():
    md._fund_disk_put("ACME", dict(_SHELL))
    assert not md._fund_disk_file("ACME").exists()
    md._fund_disk_put("ACME", {"trailingPE": 12.0, "sector": "N/A"})
    assert md._fund_disk_file("ACME").exists()


def test_all_nan_payload_gets_the_negative_ttl_in_memory():
    cache = md._FundamentalsCache(ttl_seconds=3600, neg_ttl_seconds=900)
    cache.put("ACME", dict(_SHELL))
    assert cache._store["ACME"][2] is True  # is_negative
    cache.put("GOOD", {"trailingPE": 12.0})
    assert cache._store["GOOD"][2] is False


@pytest.mark.parametrize("payload, expected", [
    ({}, True),
    (None, True),
    (dict(_SHELL), True),
    ({"sector": "Tech", "flag": True}, False),      # text only: not "all NaN"
    ({"_dividends_series": 1.0}, False),            # plumbing keys ignored
    ({"_x": 1.0, "pe": _NAN}, True),                # ...so this is all NaN
    ({"trailingPE": 0.0}, False),                   # a real zero is data
    ({"trailingPE": _NAN, "beta": 1.2}, False),
    ({"marketCap": 10}, False),
    ({"x": float("inf")}, True),
])
def test_all_nan_predicate(payload, expected):
    assert md.fundamentals_payload_is_all_nan(payload) is expected


class _ShellProvider:
    def __init__(self, payload):
        self.payload = payload
        self.source_name = "fmp"

    def get_fundamentals(self, symbol):
        return dict(self.payload)


def _row_count(db: str, symbol: str) -> int:
    with closing(sqlite3.connect(db)) as conn, conn:
        return conn.execute(
            "SELECT COUNT(*) FROM fundamentals_history WHERE symbol = ?", (symbol,)
        ).fetchone()[0]


def test_historical_store_does_not_upsert_an_all_nan_payload(tmp_path):
    db = str(tmp_path / "fund.db")
    store = HistoricalStore(db_path=db)
    typed = store.get_fundamentals("ACME", provider=_ShellProvider(_SHELL))
    assert all(math.isnan(v) for v in typed.values())
    assert store.get_fundamentals_raw("ACME", provider=_ShellProvider(_SHELL)) == {}
    assert _row_count(db, "ACME") == 0


def test_historical_store_still_upserts_a_partial_payload(tmp_path):
    db = str(tmp_path / "fund.db")
    store = HistoricalStore(db_path=db)
    store.get_fundamentals("ACME", provider=_ShellProvider({**_SHELL, "trailingPE": 14.0}))
    assert _row_count(db, "ACME") == 1
