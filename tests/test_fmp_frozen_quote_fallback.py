"""A frozen FMP quote is never served as a live price (fully offline).

FMP's ``/quote`` froze for ET at 2026-10-16 and kept answering with that price
(docs/known_issues/fmp_quote_frozen_paper_close_rejected_2026_11_16.md). A
quote from before the last completed NYSE session is treated as no quote: the
fallback chain asks Yahoo, whose answer must pass the same age rule, and
fundamentals carry no price derived from it.
"""

import json
import math
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import data.market_data as md
from data import fmp_client
from data import frozen_quote_detector as fqd
from data.fmp_client import FMPUnavailable
from settings import settings

_ET = ZoneInfo("America/New_York")


def _current() -> datetime:
    """A quote time that is current whenever the test runs."""
    return datetime.now(timezone.utc)


def _frozen() -> datetime:
    """A quote time far older than any completed session."""
    return datetime.now(timezone.utc) - timedelta(days=60)


def _row(sym, price, ts, **extra):
    row = {"symbol": sym, "price": price, "marketCap": 5_000_000.0, **extra}
    if ts is not None:
        row["timestamp"] = int(ts.timestamp())
    return row


def _yahoo(sym, price, ts):
    return md.Quote(symbol=sym, price=price, bid=float("nan"), ask=float("nan"),
                    timestamp=ts, is_stale=True, source="yfinance")


@pytest.fixture(autouse=True)
def _config(monkeypatch, tmp_path):
    for name, value in dict(
        MARKET_DATA_PROVIDER="fmp", FMP_API_KEY="test-key", FMP_FALLBACK_ENABLED=True,
        FMP_QUOTES_ENABLED=True, FMP_BARS_ENABLED=True, FUNDAMENTALS_SOURCE="yahoo",
        FMP_QUOTES_REALTIME=True, MARKET_DATA_QUOTE_TTL_SECONDS=30,
        FUNDAMENTALS_STATIC_TTL_SECONDS=86_400, PAPER_FILL_MAX_QUOTE_AGE_SECONDS=900,
        OUTPUT_DIR=str(tmp_path),
    ).items():
        monkeypatch.setattr(settings, name, value)
    fqd.reset_for_tests()
    yield
    fqd.reset_for_tests()


@pytest.fixture
def fmp(monkeypatch):
    """Fake FMP endpoints. ``rows`` maps symbol -> /quote row (or an exception)."""
    state = {"rows": {}, "calls": {}, "batch_in_plan": False, "static_calls": {}}

    def _quote(symbol):
        sym = str(symbol).upper()
        state["calls"][sym] = state["calls"].get(sym, 0) + 1
        row = state["rows"][sym]
        if isinstance(row, Exception):
            raise row
        return [dict(row)]

    payloads = {
        "profile": lambda s: [{"companyName": s, "sector": "Energy", "country": "US",
                               "marketCap": 1.5e6, "price": 20.245}],
        "key_metrics_ttm": lambda s: [{"returnOnEquityTTM": 0.2}],
        "ratios_ttm": lambda s: [{"priceToEarningsRatioTTM": 15.0, "netIncomePerShareTTM": 1.35,
                                  "priceToBookRatioTTM": 2.0, "bookValuePerShareTTM": 10.0,
                                  "dividendYieldTTM": 0.06, "grossProfitMarginTTM": 0.4}],
        "dividends": lambda s: [],
    }

    def _static(name):
        def _fn(symbol):
            state["static_calls"][name] = state["static_calls"].get(name, 0) + 1
            return payloads[name](str(symbol).upper())
        return _fn

    monkeypatch.setattr(fmp_client, "quote", _quote)
    monkeypatch.setattr(fmp_client, "batch_quote",
                        lambda syms: [r for s in syms
                                      for r in [state["rows"].get(str(s).upper())]
                                      if isinstance(r, dict)])
    monkeypatch.setattr(fmp_client, "is_endpoint_out_of_plan",
                        lambda endpoint: endpoint == "batch-quote" and not state["batch_in_plan"])
    for name in payloads:
        monkeypatch.setattr(fmp_client, name, _static(name))
    monkeypatch.setattr(md.FMPProvider, "_compute_beta", lambda self, s: float("nan"))
    return state


@pytest.fixture
def yahoo(monkeypatch):
    """Fake Yahoo quotes. ``quotes`` maps symbol -> Quote; a missing one fails."""
    state = {"quotes": {}, "calls": {}}

    def _get(self, symbol):
        sym = str(symbol).upper()
        state["calls"][sym] = state["calls"].get(sym, 0) + 1
        if sym not in state["quotes"]:
            raise md.MarketDataError(f"no yahoo quote for {sym}")
        return state["quotes"][sym]

    monkeypatch.setattr(md.YFinanceProvider, "get_latest_quote", _get)
    return state


# ---------------------------------------------------------------------------
# Live quotes, one symbol
# ---------------------------------------------------------------------------

def test_frozen_fmp_quote_is_replaced_by_a_current_yahoo_quote(fmp, yahoo):
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    yahoo["quotes"]["ET"] = _yahoo("ET", 19.61, _current())
    quote = md.CompositeProvider().get_latest_quote("ET")
    assert (quote.source, quote.price) == ("yfinance", 19.61)
    assert quote.is_stale is True


def test_fmp_quote_without_a_timestamp_is_replaced(fmp, yahoo):
    fmp["rows"]["ET"] = _row("ET", 20.245, None)
    yahoo["quotes"]["ET"] = _yahoo("ET", 19.61, _current())
    assert md.CompositeProvider().get_latest_quote("ET").source == "yfinance"


@pytest.mark.parametrize("yahoo_ts", [_frozen(), None], ids=["old", "undated"])
def test_no_quote_when_yahoo_is_not_current_either(fmp, yahoo, yahoo_ts):
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    yahoo["quotes"]["ET"] = _yahoo("ET", 19.61, yahoo_ts)
    with pytest.raises(md.MarketDataError):
        md.CompositeProvider().get_latest_quote("ET")


def test_no_quote_when_yahoo_fails(fmp, yahoo):
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    with pytest.raises(md.MarketDataError):
        md.CompositeProvider().get_latest_quote("ET")


def test_no_quote_when_fallback_is_disabled(fmp, yahoo, monkeypatch):
    monkeypatch.setattr(settings, "FMP_FALLBACK_ENABLED", False)
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    with pytest.raises(md.MarketDataError):
        md.CompositeProvider().get_latest_quote("ET")


def test_an_unavailable_quote_is_not_re_requested_inside_the_quote_ttl(fmp, yahoo):
    """The 1 Hz risk stream must not turn a dead symbol into 1 request a second."""
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    composite = md.CompositeProvider()
    for _ in range(3):
        with pytest.raises(md.MarketDataError):
            composite.get_latest_quote("ET")
        assert composite.get_quotes_batch(["ET"]) == {}
    assert fmp["calls"] == {"ET": 1} and yahoo["calls"] == {"ET": 1}


def test_current_fmp_quote_is_served_and_yahoo_is_not_asked(fmp, yahoo):
    fmp["rows"]["AAPL"] = _row("AAPL", 220.5, _current())
    quote = md.CompositeProvider().get_latest_quote("AAPL")
    assert (quote.source, quote.price) == ("fmp", 220.5)
    assert yahoo["calls"] == {}


def test_plain_fmp_failure_keeps_the_old_fallback_rule(fmp, yahoo):
    """Only a FROZEN FMP quote tightens the rule for the substitute."""
    fmp["rows"]["AAPL"] = FMPUnavailable("timeout")
    yahoo["quotes"]["AAPL"] = _yahoo("AAPL", 220.5, None)
    assert md.CompositeProvider().get_latest_quote("AAPL").source == "yfinance"


def test_max_age_zero_turns_the_check_off(fmp, yahoo, monkeypatch):
    monkeypatch.setattr(settings, "PAPER_FILL_MAX_QUOTE_AGE_SECONDS", 0)
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    assert md.CompositeProvider().get_latest_quote("ET").price == 20.245


# ---------------------------------------------------------------------------
# Live quotes, batches
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("batch_in_plan", [False, True], ids=["per_symbol", "batch_quote"])
def test_batch_substitutes_the_frozen_symbol_only(fmp, yahoo, batch_in_plan):
    fmp["batch_in_plan"] = batch_in_plan
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    fmp["rows"]["AAPL"] = _row("AAPL", 220.5, _current())
    yahoo["quotes"]["ET"] = _yahoo("ET", 19.61, _current())
    composite = md.CompositeProvider()
    out = composite.get_quotes_batch(["ET", "AAPL"])
    assert (out["ET"].source, out["ET"].price) == ("yfinance", 19.61)
    assert out["AAPL"].source == "fmp"
    assert composite.get_latest_quote("ET").source == "yfinance"   # cache holds the substitute
    assert fmp["calls"].get("ET", 0) <= 1                          # not asked twice


@pytest.mark.parametrize("batch_in_plan", [False, True], ids=["per_symbol", "batch_quote"])
def test_batch_of_only_frozen_symbols_holds_yahoo_to_the_same_rule(fmp, yahoo, batch_in_plan):
    fmp["batch_in_plan"] = batch_in_plan
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    yahoo["quotes"]["ET"] = _yahoo("ET", 19.61, _frozen())
    composite = md.CompositeProvider()
    assert composite.get_quotes_batch(["ET"]) == {}
    with pytest.raises(md.MarketDataError):
        composite.get_latest_quote("ET")


# ---------------------------------------------------------------------------
# Fundamentals
# ---------------------------------------------------------------------------

def test_fundamentals_carry_no_price_from_a_frozen_quote(fmp):
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    out = md.FMPProvider(api_key="k").get_fundamentals("ET")
    for field in ("currentPrice", "trailingPE", "priceToBook", "dividendYield"):
        assert math.isnan(out[field]), field
    # Figures that do not depend on the price stay.
    assert out["trailingEps"] == 1.35
    assert out["bookValue"] == 10.0
    assert out["grossMargins"] == 0.4


def test_fundamentals_with_a_current_quote_are_unchanged(fmp):
    fmp["rows"]["ET"] = _row("ET", 19.61, _current())
    out = md.FMPProvider(api_key="k").get_fundamentals("ET")
    assert out["currentPrice"] == 19.61
    assert (out["trailingPE"], out["priceToBook"], out["dividendYield"]) == (15.0, 2.0, 0.06)


def test_cached_ratios_are_not_rescaled_to_a_frozen_price(fmp, monkeypatch):
    provider = md.FMPProvider(api_key="k")
    fmp["rows"]["ET"] = _row("ET", 19.61, _current())
    assert provider.get_fundamentals("ET")["trailingPE"] == 15.0     # fetched and cached
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    monkeypatch.setattr(settings, "FUNDAMENTALS_QUOTE_REUSE_SECONDS", 0.0)
    monkeypatch.setattr(settings, "MARKET_DATA_QUOTE_TTL_SECONDS", 0)
    out = provider.get_fundamentals("ET")
    assert fmp["static_calls"]["ratios_ttm"] == 1                    # served from cache
    assert math.isnan(out["trailingPE"]) and math.isnan(out["currentPrice"])


# ---------------------------------------------------------------------------
# The report, fed by the provider
# ---------------------------------------------------------------------------

def test_provider_records_and_clears_frozen_symbols(fmp, yahoo, tmp_path, monkeypatch):
    monkeypatch.setattr(settings, "MARKET_DATA_QUOTE_TTL_SECONDS", 0)
    old = _frozen()
    fmp["rows"]["ET"] = _row("ET", 20.245, old)
    yahoo["quotes"]["ET"] = _yahoo("ET", 19.61, _current())
    composite = md.CompositeProvider()
    composite.get_latest_quote("ET")
    report = json.loads((tmp_path / fqd.REPORT_FILENAME).read_text())
    assert report["symbols"]["ET"]["quote_date"] == old.astimezone(_ET).date().isoformat()

    fmp["rows"]["ET"] = _row("ET", 19.61, _current())
    composite.get_latest_quote("ET")
    assert json.loads((tmp_path / fqd.REPORT_FILENAME).read_text())["symbols"] == {}


# ---------------------------------------------------------------------------
# The rule itself (session calendar)
# ---------------------------------------------------------------------------

def _et(*args) -> datetime:
    return datetime(*args, tzinfo=_ET).astimezone(timezone.utc)


@pytest.mark.parametrize(
    "now, quote_at, frozen",
    [
        (_et(2026, 11, 21, 12, 0), _et(2026, 11, 20, 15, 59), False),  # Saturday, Friday's close
        (_et(2026, 11, 23, 8, 0), _et(2026, 11, 20, 16, 0), False),    # Monday pre-open
        (_et(2026, 11, 26, 14, 0), _et(2026, 11, 25, 16, 0), False),   # Thanksgiving
        (_et(2026, 11, 17, 12, 0), _et(2026, 11, 16, 9, 20), False),   # inside the 15-min grace
        (_et(2026, 11, 17, 12, 0), _et(2026, 11, 16, 9, 0), True),
        (_et(2026, 12, 28, 12, 0), _et(2026, 10, 16, 15, 35), True),   # ET, as found
    ],
    ids=["weekend", "pre_open", "holiday", "grace", "before_session", "et_case"],
)
def test_rule_uses_the_last_completed_session(now, quote_at, frozen):
    from data.quote_staleness import quote_staleness, stale_quote_cutoff

    reason = quote_staleness(_yahoo("X", 1.0, quote_at), stale_quote_cutoff(now))
    assert (reason is not None) is frozen


# ---------------------------------------------------------------------------
# Paper marking and Quick Trade keep their own, stricter fallback rule
# ---------------------------------------------------------------------------

@pytest.fixture
def paper(monkeypatch, fmp, yahoo):
    """ET frozen on FMP, Yahoo quote current by the session rule. ``trade`` is
    what Yahoo's latest 1-minute trade returns to the paper fallback."""
    import data.market_data
    from pilots import price_provider

    state = {"trade": None}
    monkeypatch.setattr(md.YFinanceProvider, "get_latest_trade", lambda self, s: state["trade"])
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    yahoo["quotes"]["ET"] = _yahoo("ET", 19.61, _current() - timedelta(minutes=40))
    composite = md.CompositeProvider()
    monkeypatch.setattr(data.market_data, "get_provider", lambda: composite)
    price_provider._reset_stale_quote_fallback_cache()
    yield state
    price_provider._reset_stale_quote_fallback_cache()


@pytest.mark.parametrize("flag", [False, True], ids=["fallback_off", "no_recent_trade"])
def test_paper_paths_do_not_price_on_the_substitute_quote(paper, monkeypatch, flag):
    from pilots import price_provider

    monkeypatch.setattr(settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", flag)
    assert price_provider.get_latest_prices(["ET"]) == {}
    price, reason = price_provider.get_checked_quote("ET")
    assert price is None and "frozen" in reason


def test_paper_paths_use_a_recent_yahoo_trade_when_the_fallback_is_on(paper, monkeypatch):
    from pilots import price_provider

    monkeypatch.setattr(settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", True)
    paper["trade"] = (19.60, _current())
    assert price_provider.get_latest_prices(["ET"]) == {"ET": 19.60}
    assert price_provider.get_checked_quote("ET") == (19.60, None)


@pytest.mark.parametrize("case", ["yahoo_fails", "yahoo_undated", "fallback_disabled"])
def test_paper_fallback_still_runs_when_there_is_no_substitute(paper, yahoo, monkeypatch, case):
    """With no current substitute the paper paths still try their own Yahoo
    trade, as they did when the composite handed them the frozen quote."""
    from pilots import price_provider

    monkeypatch.setattr(settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", True)
    paper["trade"] = (19.60, _current())
    if case == "yahoo_fails":
        del yahoo["quotes"]["ET"]
    elif case == "yahoo_undated":
        yahoo["quotes"]["ET"] = _yahoo("ET", 19.61, None)
    else:
        monkeypatch.setattr(settings, "FMP_FALLBACK_ENABLED", False)
    for _ in range(2):  # second round: served from the "no current quote" memo
        price_provider._reset_stale_quote_fallback_cache()
        assert price_provider.get_latest_prices(["ET"]) == {"ET": 19.60}
        assert price_provider.get_checked_quote("ET") == (19.60, None)


def test_quick_trade_says_stale_when_nothing_has_a_price(paper, yahoo):
    from pilots import price_provider

    del yahoo["quotes"]["ET"]
    price, reason = price_provider.get_checked_quote("ET")
    assert price is None and reason.startswith("stale quote:") and "frozen" in reason


# ---------------------------------------------------------------------------
# Review findings
# ---------------------------------------------------------------------------

def test_an_age_rule_that_raises_fails_closed(fmp, yahoo, monkeypatch):
    import shared.market_hours

    def _boom(now):
        raise RuntimeError("calendar broke")

    monkeypatch.setattr(shared.market_hours, "last_completed_session_open", _boom)
    fmp["rows"]["ET"] = _row("ET", 20.245, _current())
    yahoo["quotes"]["ET"] = _yahoo("ET", 19.61, None)
    composite = md.CompositeProvider()
    with pytest.raises(md.MarketDataError):
        composite.get_latest_quote("ET")
    composite = md.CompositeProvider()
    assert composite.get_quotes_batch(["ET"]) == {}
    out = md.FMPProvider(api_key="k").get_fundamentals("ET")
    assert math.isnan(out["currentPrice"]) and out["trailingEps"] == 1.35


@pytest.mark.parametrize("drop", ["invalidate_quote", "clear_quote_cache"])
def test_a_forced_refresh_forgets_no_current_quote(fmp, yahoo, drop):
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    composite = md.CompositeProvider()
    with pytest.raises(md.MarketDataError):
        composite.get_latest_quote("ET")
    fmp["rows"]["ET"] = _row("ET", 19.61, _current())
    getattr(composite, drop)(*(["ET"] if drop == "invalidate_quote" else []))
    assert composite.get_latest_quote("ET").price == 19.61


def test_ratios_are_never_stamped_with_a_frozen_price(fmp, monkeypatch):
    """The fundamentals quote is current but too old to stamp with, and the
    fresh stamp request comes back frozen: nothing may be cached from it."""
    monkeypatch.setattr(settings, "FUNDAMENTALS_QUOTE_REUSE_SECONDS", 3900.0)
    clock = {"now": 1_000_000.0}
    monkeypatch.setattr(md, "_wall_clock", lambda: clock["now"])
    fmp["rows"]["ET"] = _row("ET", 19.61, _current())
    provider = md.FMPProvider(api_key="k")
    provider.get_latest_quote("ET")
    clock["now"] += 600
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    provider.get_fundamentals("ET")
    provider.get_fundamentals("ET")
    assert fmp["static_calls"]["ratios_ttm"] == 2      # unstamped, so not cached


def test_batch_with_only_frozen_answers_still_retries_fmp_for_an_omitted_row(fmp, yahoo):
    fmp["batch_in_plan"] = True
    fmp["rows"]["ET"] = _row("ET", 20.245, _frozen())
    fmp["rows"]["AAPL"] = FMPUnavailable("omitted from the batch")
    yahoo["quotes"]["ET"] = _yahoo("ET", 19.61, _current())
    yahoo["quotes"]["AAPL"] = _yahoo("AAPL", 220.5, _current())
    md.CompositeProvider().get_quotes_batch(["ET", "AAPL"])
    assert fmp["calls"].get("AAPL") == 1
