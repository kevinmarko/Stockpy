"""Yahoo RSS: at most once per symbol per YAHOO_RSS_MIN_REFETCH_HOURS, spread over the day
(spread-refresh PR, 2026-12-01).

Live evidence: the feed was requested for every symbol every hourly cycle and Yahoo answered
HTTP 429 each cycle. The fetch time of each (symbol, yahoo_rss) is persisted in
``sentiment_fetch_coverage``, so it survives a restart; a cycle requests at most
YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE due symbols (stalest first when ``plan_cycle`` is called).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from unittest.mock import MagicMock, patch

import pytest

import data.sentiment_sources as ss
from data.historical_store import HistoricalStore
from data.sentiment_sources import (
    CompositeSentimentSource,
    SentimentSource,
    YahooRSSSource,
)
from settings import Settings, settings


@pytest.fixture(autouse=True)
def _yahoo_env(monkeypatch):
    monkeypatch.setattr(settings, "SENTIMENT_AUDIT_ENABLED", True)
    monkeypatch.setattr(settings, "YAHOO_RSS_MIN_REFETCH_HOURS", 24.0)
    monkeypatch.setattr(settings, "YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE", 20)
    ss.reset_yahoo_rss_limiter()
    # no real sleeping between requests
    monkeypatch.setattr(ss, "_YAHOO_RSS_MIN_INTERVAL_SECONDS", 0.0)
    yield
    ss.reset_yahoo_rss_limiter()


def _feed() -> MagicMock:
    xml = (
        '<?xml version="1.0"?><rss><channel><item><title>Acme beats estimates</title>'
        f"<pubDate>{format_datetime(datetime.now(timezone.utc))}</pubDate></item></channel></rss>"
    ).encode()
    resp = MagicMock()
    resp.content = xml
    resp.status_code = 200
    resp.raise_for_status = MagicMock()
    return resp


def _composite() -> CompositeSentimentSource:
    """A fresh composite = what a daemon restart builds."""
    comp = CompositeSentimentSource(sources={"yahoo_rss": YahooRSSSource()})
    comp.reset_cycle()
    return comp


def _requested(get: MagicMock) -> list[str]:
    return [c.kwargs["params"]["s"] for c in get.call_args_list]


def test_defaults():
    assert Settings.model_fields["YAHOO_RSS_MIN_REFETCH_HOURS"].default == 24.0
    assert Settings.model_fields["YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE"].default == 20


def test_symbol_fetched_once_then_skipped_even_after_a_restart():
    with patch("data.sentiment_sources.requests.get", return_value=_feed()) as get:
        _composite().fetch_and_archive("AAPL")
        _composite().fetch_and_archive("AAPL")        # restart: new composite, same DB
        c3 = _composite()
        c3.fetch_and_archive("AAPL")                  # next hourly cycle
    assert _requested(get) == ["AAPL"]


def test_symbol_is_due_again_after_the_interval():
    with patch("data.sentiment_sources.requests.get", return_value=_feed()) as get:
        _composite().fetch_and_archive("AAPL")
        old = datetime.now(timezone.utc) - timedelta(hours=25)
        assert HistoricalStore().save_sentiment_fetch_coverage("AAPL", "yahoo_rss", old, old)
        _composite().fetch_and_archive("AAPL")
    assert _requested(get) == ["AAPL", "AAPL"]


def test_zero_hours_restores_a_fetch_every_cycle(monkeypatch):
    monkeypatch.setattr(settings, "YAHOO_RSS_MIN_REFETCH_HOURS", 0.0)
    with patch("data.sentiment_sources.requests.get", return_value=_feed()) as get:
        _composite().fetch_and_archive("AAPL")
        _composite().fetch_and_archive("AAPL")
    assert _requested(get) == ["AAPL", "AAPL"]


def test_failed_request_leaves_the_symbol_due():
    with patch("data.sentiment_sources.requests.get", side_effect=RuntimeError("429")):
        _composite().fetch_and_archive("AAPL")
    with patch("data.sentiment_sources.requests.get", return_value=_feed()) as get:
        _composite().fetch_and_archive("AAPL")
    assert _requested(get) == ["AAPL"]


def test_429_cooldown_skip_is_not_recorded_as_a_fetch():
    import time as _time
    with patch.object(ss, "_yahoo_rss_cooldown_until", _time.monotonic() + 300.0):
        with patch("data.sentiment_sources.requests.get", return_value=_feed()) as get:
            _composite().fetch_and_archive("AAPL")
        get.assert_not_called()
    with patch("data.sentiment_sources.requests.get", return_value=_feed()) as get:
        _composite().fetch_and_archive("AAPL")
    assert _requested(get) == ["AAPL"]


def test_per_cycle_cap_spreads_due_symbols_over_cycles(monkeypatch):
    symbols = [f"S{i:02d}" for i in range(30)]
    with patch("data.sentiment_sources.requests.get", return_value=_feed()) as get:
        comp = _composite()
        for sym in symbols:
            comp.fetch_and_archive(sym)
        assert len(get.call_args_list) == 20           # capped, not 30
        comp.reset_cycle()                              # next hourly cycle
        for sym in symbols:
            comp.fetch_and_archive(sym)
    assert sorted(_requested(get)) == symbols           # the other 10, nothing twice


def test_plan_cycle_takes_the_stalest_due_symbols_first(monkeypatch):
    monkeypatch.setattr(settings, "YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE", 2)
    now = datetime.now(timezone.utc)
    store = HistoricalStore()
    for sym, hours in (("AAA", 30), ("BBB", 90), ("CCC", 50), ("DDD", 2)):
        t = now - timedelta(hours=hours)
        assert store.save_sentiment_fetch_coverage(sym, "yahoo_rss", t, t)
    order = ["AAA", "BBB", "CCC", "DDD", "EEE"]       # EEE never fetched: stalest of all
    with patch("data.sentiment_sources.requests.get", return_value=_feed()) as get:
        comp = _composite()
        comp.plan_cycle(order)
        for sym in order:
            comp.fetch_and_archive(sym)
    assert sorted(_requested(get)) == ["BBB", "EEE"]   # never-fetched, then oldest; DDD not due


def test_cap_zero_means_no_cap(monkeypatch):
    monkeypatch.setattr(settings, "YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE", 0)
    with patch("data.sentiment_sources.requests.get", return_value=_feed()) as get:
        comp = _composite()
        for i in range(30):
            comp.fetch_and_archive(f"S{i:02d}")
    assert len(get.call_args_list) == 30


def test_explicit_since_backfill_ignores_pacing():
    since = datetime.now(timezone.utc) - timedelta(days=3)
    with patch("data.sentiment_sources.requests.get", return_value=_feed()) as get:
        comp = _composite()
        comp.fetch_and_archive("AAPL")
        comp.fetch_and_archive("AAPL", since=since)
    assert _requested(get) == ["AAPL", "AAPL"]


def test_other_sources_are_still_asked_every_cycle():
    calls: list[str] = []

    class _Other(SentimentSource):
        name = "other"

        def fetch(self, symbol, since):
            calls.append(symbol)
            return []

    def build():
        comp = CompositeSentimentSource(sources={"yahoo_rss": YahooRSSSource(), "other": _Other()})
        comp.reset_cycle()
        return comp

    with patch("data.sentiment_sources.requests.get", return_value=_feed()) as get:
        build().fetch_and_archive("AAPL")
        build().fetch_and_archive("AAPL")
    assert _requested(get) == ["AAPL"]
    assert calls == ["AAPL", "AAPL"]


def test_fetch_all_never_records_a_fetch_time():
    """fetch_all archives nothing, so it must not claim the symbol is covered."""
    with patch("data.sentiment_sources.requests.get", return_value=_feed()) as get:
        _composite().fetch_all("AAPL")
        _composite().fetch_all("AAPL")
    assert _requested(get) == ["AAPL", "AAPL"]


def test_yahoo_fetch_checked_distinguishes_failure_from_empty():
    src = YahooRSSSource()
    empty = MagicMock(content=b'<?xml version="1.0"?><rss><channel></channel></rss>', status_code=200)
    empty.raise_for_status = MagicMock()
    with patch("data.sentiment_sources.requests.get", return_value=empty):
        assert src.fetch_checked("AAPL", datetime.now(timezone.utc) - timedelta(days=1)) == []
    with patch("data.sentiment_sources.requests.get", side_effect=RuntimeError("boom")):
        assert src.fetch_checked("AAPL", datetime.now(timezone.utc) - timedelta(days=1)) is None
        assert src.fetch("AAPL", datetime.now(timezone.utc) - timedelta(days=1)) == []


def test_br15_003_a_symbol_that_keeps_failing_cannot_hog_the_capped_slots(monkeypatch):
    """BAD fails every time and is never stamped; before the fix it sorted as
    never-fetched (stalest) every cycle and took a capped slot forever. It now
    stays due (retried) but sorts behind names that have not just failed."""
    monkeypatch.setattr(settings, "YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE", 1)

    def _get(*_a, **kw):
        if kw["params"]["s"] == "BAD":
            raise RuntimeError("404")
        return _feed()

    with patch("data.sentiment_sources.requests.get", side_effect=_get) as get:
        comp = _composite()
        comp.plan_cycle(["BAD"])
        comp.fetch_and_archive("BAD")                   # fails
        comp.reset_cycle()                              # next hourly cycle
        comp.plan_cycle(["BAD", "GOOD"])
        comp.fetch_and_archive("BAD")
        comp.fetch_and_archive("GOOD")
    assert _requested(get) == ["BAD", "GOOD"]           # GOOD gets the slot, BAD waits a turn
