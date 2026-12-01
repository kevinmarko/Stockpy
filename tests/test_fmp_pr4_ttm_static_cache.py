"""FMP PR 4, item A8: ``key-metrics-ttm`` and ``ratios-ttm`` ride the 24 h
static-endpoint cache (``data/market_data.py::FMPProvider.get_fundamentals``),
and a cached ratios payload's price-dependent ratios follow the fresh quote.

Offline: ``fmp_client`` endpoints are replaced by counting fakes; the root
conftest redirects the fundamentals disk cache per test.
"""
from __future__ import annotations

import math

import pytest

import data.market_data as md
from data.fmp_client import FMPUnavailable
from settings import settings


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1_000_000.0}
    monkeypatch.setattr(md, "_wall_clock", lambda: state["now"])
    return state


@pytest.fixture
def fmp(monkeypatch):
    from data import fmp_client

    counts: dict = {}
    payloads = {
        "quote": [{"price": 100.0, "marketCap": 2_000_000.0}],
        "profile": [{"companyName": "Apple", "sector": "Technology", "marketCap": 1_500_000.0}],
        "key_metrics_ttm": [{"returnOnEquityTTM": 0.2}],
        "ratios_ttm": [{"priceToEarningsRatioTTM": 20.0, "netIncomePerShareTTM": 5.0,
                        "priceToBookRatioTTM": 4.0, "bookValuePerShareTTM": 25.0,
                        "dividendYieldTTM": 0.02, "grossProfitMarginTTM": 0.4}],
        "dividends": [],
        "shares_float": [{"outstandingShares": 100_000.0}],
    }

    def _make(name):
        def _fn(symbol):
            counts[name] = counts.get(name, 0) + 1
            return payloads[name]
        return _fn

    for name in payloads:
        monkeypatch.setattr(fmp_client, name, _make(name))
    monkeypatch.setattr(md.FMPProvider, "_compute_beta", lambda self, s: float("nan"))
    monkeypatch.setattr(settings, "FUNDAMENTALS_STATIC_TTL_SECONDS", 86_400)
    return {"counts": counts, "payloads": payloads}


def test_second_call_within_the_ttl_makes_no_ttm_request(fmp, clock):
    provider = md.FMPProvider(api_key="k")
    provider.get_fundamentals("AAPL")
    clock["now"] += 5 * 3600  # a later fundamentals miss, same day
    provider.get_fundamentals("AAPL")
    assert fmp["counts"]["key_metrics_ttm"] == 1
    assert fmp["counts"]["ratios_ttm"] == 1
    assert fmp["counts"]["quote"] == 2  # the quote is still fresh every time


def test_a_new_provider_reads_the_ttm_payloads_from_disk(fmp, clock):
    md.FMPProvider(api_key="k").get_fundamentals("AAPL")
    md.FMPProvider(api_key="k").get_fundamentals("AAPL")
    assert fmp["counts"]["ratios_ttm"] == 1 and fmp["counts"]["key_metrics_ttm"] == 1


def test_refetched_after_the_jittered_ttl(fmp, clock):
    provider = md.FMPProvider(api_key="k")
    provider.get_fundamentals("AAPL")
    clock["now"] += md._jittered_ttl("AAPL", 86_400) + 1
    provider.get_fundamentals("AAPL")
    assert fmp["counts"]["ratios_ttm"] == 2


def test_cached_price_ratios_follow_the_fresh_quote(fmp, clock):
    provider = md.FMPProvider(api_key="k")
    first = provider.get_fundamentals("AAPL")
    assert first["trailingPE"] == pytest.approx(20.0)
    clock["now"] += 60  # past the shared /quote window (FMP PR 8): the next refresh asks FMP again
    fmp["payloads"]["quote"] = [{"price": 110.0, "marketCap": 2_200_000.0}]
    second = provider.get_fundamentals("AAPL")
    assert fmp["counts"]["ratios_ttm"] == 1
    assert second["trailingPE"] == pytest.approx(22.0)        # 20 x 110/100
    assert second["priceToBook"] == pytest.approx(4.4)        # 4 x 110/100
    assert second["dividendYield"] == pytest.approx(0.02 / 1.1)
    assert second["bookValue"] == pytest.approx(25.0)         # filing-driven: unchanged
    assert second["grossMargins"] == pytest.approx(0.4)


def test_cached_price_ratios_are_dropped_without_a_stamp_or_fresh_price():
    cached = [{"priceToEarningsRatioTTM": 20.0, "priceToBookRatioTTM": 4.0,
               "dividendYieldTTM": 0.02, "bookValuePerShareTTM": 25.0}]
    out = md.FMPProvider._refresh_cached_ratios(cached, [{"price": 110.0}])[0]
    assert out["priceToEarningsRatioTTM"] is None and out["priceToBookRatioTTM"] is None
    assert out["dividendYieldTTM"] is None and out["bookValuePerShareTTM"] == 25.0
    stamped = [dict(cached[0], **{md._QUOTE_PRICE_STAMP: 100.0})]
    no_quote = md.FMPProvider._refresh_cached_ratios(stamped, None)[0]
    assert no_quote["priceToEarningsRatioTTM"] is None
    assert md._QUOTE_PRICE_STAMP not in no_quote


def test_quote_down_with_only_cached_ttm_falls_back_to_the_chain(fmp, clock, monkeypatch):
    from data import fmp_client

    provider = md.FMPProvider(api_key="k")
    provider.get_fundamentals("AAPL")

    clock["now"] += 60  # past the shared /quote window (FMP PR 8): the next refresh asks FMP again
    def _down(symbol):
        raise FMPUnavailable("down")

    monkeypatch.setattr(fmp_client, "quote", _down)
    assert provider.get_fundamentals("AAPL") == {}


def test_quote_down_with_fresh_ttm_still_maps(fmp, clock, monkeypatch):
    from data import fmp_client

    def _down(symbol):
        raise FMPUnavailable("down")

    monkeypatch.setattr(fmp_client, "quote", _down)
    provider = md.FMPProvider(api_key="k")
    out = provider.get_fundamentals("AAPL")
    assert out and math.isnan(out["currentPrice"])
    # No quote price to stamp: the fresh ratios are served as FMP gave them,
    # and NOT cached (an unstamped copy could not follow the price later).
    assert out["trailingPE"] == pytest.approx(20.0)
    provider.get_fundamentals("AAPL")
    assert fmp["counts"]["ratios_ttm"] == 2
    assert fmp["counts"]["key_metrics_ttm"] == 1


# ---------------------------------------------------------------------------
# Review round F7 / F8
# ---------------------------------------------------------------------------

def test_a_split_sized_move_refetches_ratios_instead_of_rescaling(fmp, clock):
    # F7: a 2:1 split halves the price; the cached payload's EPS / book value
    # are on the old share basis, so rescaling P/E by 50/100 would be wrong.
    provider = md.FMPProvider(api_key="k")
    provider.get_fundamentals("AAPL")
    clock["now"] += 60  # past the shared /quote window (FMP PR 8): the next refresh asks FMP again
    fmp["payloads"]["quote"] = [{"price": 50.0, "marketCap": 2_000_000.0}]
    fmp["payloads"]["ratios_ttm"] = [{"priceToEarningsRatioTTM": 20.0, "netIncomePerShareTTM": 2.5,
                                      "priceToBookRatioTTM": 4.0, "bookValuePerShareTTM": 12.5,
                                      "dividendYieldTTM": 0.02, "grossProfitMarginTTM": 0.4}]
    out = provider.get_fundamentals("AAPL")
    assert fmp["counts"]["ratios_ttm"] == 2  # refetched, not rescaled
    assert out["trailingPE"] == pytest.approx(20.0)  # the new-basis answer
    assert out["bookValue"] == pytest.approx(12.5)
    provider.get_fundamentals("AAPL")  # the refetch re-stamped the cache at 50
    assert fmp["counts"]["ratios_ttm"] == 2


def test_a_split_sized_move_with_the_refetch_failing_drops_the_price_ratios(fmp, clock, monkeypatch):
    from data import fmp_client

    provider = md.FMPProvider(api_key="k")
    provider.get_fundamentals("AAPL")
    clock["now"] += 60  # past the shared /quote window (FMP PR 8): the next refresh asks FMP again
    fmp["payloads"]["quote"] = [{"price": 50.0, "marketCap": 2_000_000.0}]

    def _down(symbol):
        raise FMPUnavailable("down")

    monkeypatch.setattr(fmp_client, "ratios_ttm", _down)
    out = provider.get_fundamentals("AAPL")
    assert math.isnan(out["trailingPE"]) and math.isnan(out["priceToBook"])  # never 20 x 0.5
    assert math.isnan(out["dividendYield"])


def test_rescale_bound_unit():
    stamped = [{"priceToEarningsRatioTTM": 20.0, md._QUOTE_PRICE_STAMP: 100.0}]
    assert not md.FMPProvider._ratios_stamp_moved_too_far(stamped, [{"price": 124.0}])
    assert md.FMPProvider._ratios_stamp_moved_too_far(stamped, [{"price": 126.0}])
    assert md.FMPProvider._ratios_stamp_moved_too_far(stamped, [{"price": 50.0}])
    assert not md.FMPProvider._ratios_stamp_moved_too_far(stamped, None)
    out = md.FMPProvider._refresh_cached_ratios(stamped, [{"price": 50.0}])[0]
    assert out["priceToEarningsRatioTTM"] is None  # out of bound: dropped, not rescaled
    ok = md.FMPProvider._refresh_cached_ratios(stamped, [{"price": 120.0}])[0]
    assert ok["priceToEarningsRatioTTM"] == pytest.approx(24.0)


@pytest.mark.parametrize("bad_price", [0.0, -5.0])
def test_a_non_positive_quote_price_is_not_stamped_or_cached(fmp, clock, bad_price):
    # F8: a zero / negative quote price must not be stamped: the cached copy
    # would then drop P/E, P/B and yield for a whole day.
    fmp["payloads"]["quote"] = [{"price": bad_price, "marketCap": 2_000_000.0}]
    provider = md.FMPProvider(api_key="k")
    provider.get_fundamentals("AAPL")
    fmp["payloads"]["quote"] = [{"price": 100.0, "marketCap": 2_000_000.0}]
    out = provider.get_fundamentals("AAPL")
    assert fmp["counts"]["ratios_ttm"] == 2  # not cached: fetched fresh
    assert out["trailingPE"] == pytest.approx(20.0)
    assert md._stamp_quote_price([{"a": 1}], [{"price": bad_price}]) == [{"a": 1}]
    assert not md.FMPProvider._static_payload_is_cacheable(
        "ratios_ttm", [{"a": 1, md._QUOTE_PRICE_STAMP: bad_price}])
