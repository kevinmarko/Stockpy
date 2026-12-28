"""FMP PR 4, item A8: ``key-metrics-ttm`` and ``ratios-ttm`` ride the 24 h
static-endpoint cache (``data/market_data.py::FMPProvider.get_fundamentals``),
and a cached ratios payload's price-dependent ratios follow the fresh quote.

Offline: ``fmp_client`` endpoints are replaced by counting fakes; the root
conftest redirects the fundamentals disk cache per test.
"""
from __future__ import annotations

import math
import time

import pytest

import data.market_data as md
from data.fmp_client import FMPUnavailable
from settings import settings


@pytest.fixture
def clock(monkeypatch):
    state = {"now": 1_000_000.0}
    monkeypatch.setattr(md, "_wall_clock", lambda: state["now"])
    # These tests check ratio rescaling against a NEW quote and step the clock
    # 60 s to mean "a later refresh asks FMP again". Pin the fundamentals quote
    # reuse window (FUNDAMENTALS_QUOTE_REUSE_SECONDS, 65 min by default since
    # 2026-12-04) to the quote cache TTL so that still holds; the window itself
    # is tested in tests/test_market_data_cycle_quote_reuse.py and
    # tests/test_fmp_pr8_quote_once_ttm_cache.py.
    monkeypatch.setattr(settings, "FUNDAMENTALS_QUOTE_REUSE_SECONDS", 0.0)
    return state


@pytest.fixture
def fmp(monkeypatch):
    from data import fmp_client

    counts: dict = {}
    payloads = {
        "quote": [{"price": 100.0, "marketCap": 2_000_000.0}],
        "profile": [{"companyName": "Apple", "sector": "Technology", "marketCap": 1_500_000.0,
                     "country": "US"}],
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
            if name != "quote":
                return payloads[name]
            # A current vendor timestamp: an undated quote counts as frozen
            # (data/quote_staleness.py) and these tests are about the ratios.
            return [{"timestamp": int(time.time()), **row} for row in payloads[name]]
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
    check = md.FMPProvider._ratios_basis_check
    assert check("AAPL", stamped, [{"price": 124.0}]).reason == "restamped"
    assert check("AAPL", stamped, [{"price": 126.0}]).reason == "move_too_far"
    assert check("AAPL", stamped, [{"price": 50.0}]).reason == "move_too_far"
    assert check("AAPL", stamped, None).reason == "no_price"
    out = md.FMPProvider._refresh_cached_ratios(stamped, [{"price": 50.0}])[0]
    assert out["priceToEarningsRatioTTM"] is None  # out of bound: dropped, not rescaled
    ok = md.FMPProvider._refresh_cached_ratios(stamped, [{"price": 120.0}])[0]
    assert ok["priceToEarningsRatioTTM"] == pytest.approx(24.0)


# --------------------------------------------------------------------------- #
# br009: a split-sized basis change under the 25% move bound
# --------------------------------------------------------------------------- #
@pytest.fixture
def calendar(monkeypatch):
    """A counting fake of FMP's splits-calendar (default: a known, empty window)."""
    from data import fmp_client

    state = {"calls": 0, "rows": []}

    def _fn(from_date, to_date):
        state["calls"] += 1
        return state["rows"]

    monkeypatch.setattr(fmp_client, "splits_calendar", _fn, raising=False)
    return state


def _split_row(sym, date_iso, num=5, den=4):
    return {"symbol": sym, "date": date_iso, "numerator": num, "denominator": den, "splitType": "stock-split"}


def _second_cycle(provider, fmp, clock, price, symbol="AAPL"):
    provider.get_fundamentals(symbol)
    clock["now"] += 60  # past the shared /quote window: the next refresh asks FMP again
    fmp["payloads"]["quote"] = [{"price": price, "marketCap": 2_000_000.0}]
    return provider.get_fundamentals(symbol)


def test_br009_a_5_4_split_in_the_window_refetches_instead_of_rescaling(fmp, clock, calendar):
    # clock 1_000_000 s is 1970-01-12 08:46 ET (before the open): an ex-date that day is after the stamp.
    calendar["rows"] = [_split_row("AAPL", "1970-01-12")]
    provider = md.FMPProvider(api_key="k")
    provider.get_fundamentals("AAPL")
    clock["now"] += 60
    fmp["payloads"]["quote"] = [{"price": 80.0, "marketCap": 1_600_000.0}]  # -20%: inside the old bound
    fmp["payloads"]["ratios_ttm"] = [{"priceToEarningsRatioTTM": 16.0, "netIncomePerShareTTM": 5.0,
                                      "priceToBookRatioTTM": 3.2, "bookValuePerShareTTM": 25.0,
                                      "dividendYieldTTM": 0.025}]
    out = provider.get_fundamentals("AAPL")
    assert fmp["counts"]["ratios_ttm"] == 2
    assert out["trailingPE"] == pytest.approx(16.0)       # the refetched payload, not 20 x 0.8


def test_br009_split_in_the_window_with_the_refetch_failing_drops_price_and_per_share_fields(
        fmp, clock, calendar, monkeypatch):
    from data import fmp_client

    calendar["rows"] = [_split_row("AAPL", "1970-01-12")]
    provider = md.FMPProvider(api_key="k")
    provider.get_fundamentals("AAPL")
    clock["now"] += 60
    fmp["payloads"]["quote"] = [{"price": 80.0, "marketCap": 1_600_000.0}]

    def _down(symbol):
        raise FMPUnavailable("down")

    monkeypatch.setattr(fmp_client, "ratios_ttm", _down)
    out = provider.get_fundamentals("AAPL")
    for key in ("trailingPE", "priceToBook", "dividendYield", "trailingEps", "bookValue"):
        assert math.isnan(out[key]), key


def test_br009_known_empty_calendar_still_rescales_a_twenty_percent_fall(fmp, clock, calendar):
    out = _second_cycle(md.FMPProvider(api_key="k"), fmp, clock, 80.0)
    assert fmp["counts"]["ratios_ttm"] == 1
    assert out["trailingPE"] == pytest.approx(16.0)       # 20 x 0.8
    assert out["trailingEps"] == pytest.approx(5.0)


def test_br009_unknown_calendar_refetches_on_a_ten_percent_fall(fmp, clock):
    # No calendar fake: with no FMP key the request is skipped, so the calendar is unknown.
    _second_cycle(md.FMPProvider(api_key="k"), fmp, clock, 90.0)
    assert fmp["counts"]["ratios_ttm"] == 2               # -10% and unknown: refetch


def test_br009_unknown_calendar_rescales_a_ten_percent_rise(fmp, clock):
    out = _second_cycle(md.FMPProvider(api_key="k"), fmp, clock, 110.0)
    assert fmp["counts"]["ratios_ttm"] == 1               # a rise cannot be a forward split
    assert out["trailingPE"] == pytest.approx(22.0)


def test_br009_ex_date_before_the_stamp_is_ignored(fmp, clock, calendar):
    calendar["rows"] = [_split_row("AAPL", "1970-01-10")]
    out = _second_cycle(md.FMPProvider(api_key="k"), fmp, clock, 80.0)
    assert fmp["counts"]["ratios_ttm"] == 1
    assert out["trailingPE"] == pytest.approx(16.0)


def test_br009_calendar_is_fetched_once_per_et_day_across_symbols_and_cycles(fmp, clock, calendar):
    provider = md.FMPProvider(api_key="k")
    symbols = ("AAPL", "MSFT", "NVDA")
    for sym in symbols:
        provider.get_fundamentals(sym)            # first fetch: stamped, no check yet
    for _ in range(2):
        clock["now"] += 60
        for sym in symbols:
            provider.get_fundamentals(sym)        # cached ratios: basis check each time
    assert calendar["calls"] == 1
    assert fmp["counts"]["ratios_ttm"] == 3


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
