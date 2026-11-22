"""Yahoo RSS throttle + 429 cooldown (data/sentiment_sources.py)."""
from __future__ import annotations

from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from data import sentiment_sources as ss


@pytest.fixture(autouse=True)
def _reset():
    ss.reset_yahoo_rss_limiter()
    yield
    ss.reset_yahoo_rss_limiter()


def _resp(status):
    r = MagicMock()
    r.status_code = status
    r.content = b"<rss><channel></channel></rss>"
    if status >= 400:
        r.raise_for_status.side_effect = RuntimeError(f"HTTP {status}")
    return r


SINCE = datetime(2020, 1, 1, tzinfo=timezone.utc)


def test_cooldown_opens_after_three_429s_and_fourth_call_makes_no_request(caplog):
    src = ss.YahooRSSSource()
    with patch("data.sentiment_sources.requests.get", return_value=_resp(429)) as get, \
         patch("data.sentiment_sources.time.sleep"):
        for sym in ("A", "B", "C"):
            assert src.fetch(sym, SINCE) == []
        assert get.call_count == 3
        caplog.clear()
        with caplog.at_level("WARNING"):
            assert src.fetch("D", SINCE) == []
            assert src.fetch("E", SINCE) == []
        assert get.call_count == 3
    assert not [r for r in caplog.records if "skipping Yahoo" in r.getMessage()]


def test_cooldown_warning_logged_once(caplog):
    src = ss.YahooRSSSource()
    with patch("data.sentiment_sources.requests.get", return_value=_resp(429)), \
         patch("data.sentiment_sources.time.sleep"), caplog.at_level("WARNING"):
        for sym in "ABCDEF":
            src.fetch(sym, SINCE)
    assert len([r for r in caplog.records if "skipping Yahoo" in r.getMessage()]) == 1


def test_non_429_resets_counter():
    src = ss.YahooRSSSource()
    seq = [_resp(429), _resp(429), _resp(200), _resp(429), _resp(429), _resp(429)]
    with patch("data.sentiment_sources.requests.get", side_effect=seq) as get, \
         patch("data.sentiment_sources.time.sleep"):
        for sym in "ABCDEF":
            src.fetch(sym, SINCE)
        # 200 reset the run, so the cooldown opened only after the final three 429s
        assert get.call_count == 6
        src.fetch("G", SINCE)
        assert get.call_count == 6


def test_cooldown_expires():
    src = ss.YahooRSSSource()
    with patch("data.sentiment_sources.requests.get", return_value=_resp(429)) as get, \
         patch("data.sentiment_sources.time.sleep"):
        for sym in "ABC":
            src.fetch(sym, SINCE)
        ss._yahoo_rss_cooldown_until = 1.0  # long in the past
        src.fetch("D", SINCE)
        assert get.call_count == 4


def test_throttle_spaces_calls():
    src = ss.YahooRSSSource()
    with patch("data.sentiment_sources.requests.get", return_value=_resp(200)), \
         patch("data.sentiment_sources.time.sleep") as sleep:
        src.fetch("A", SINCE)
        src.fetch("B", SINCE)
    waits = [c.args[0] for c in sleep.call_args_list]
    assert waits and 0 < max(waits) <= ss._YAHOO_RSS_MIN_INTERVAL_SECONDS
