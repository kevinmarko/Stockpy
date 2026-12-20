"""
tests/test_sentiment_sources.py
================================
Unit tests for data/sentiment_sources.py (Sentiment Pipeline Phase 3).

All HTTP/API calls are monkeypatched; no real network requests are made.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import pytest
from zoneinfo import ZoneInfo

import data.sentiment_sources as sentiment_sources_mod
from data.sentiment_sources import (
    CompositeSentimentSource,
    EdgarSource,
    GDELTSource,
    GDELTVolumeSource,
    GoogleNewsRSSSource,
    SentimentDocument,
    YahooRSSSource,
    _SOURCE_PRIORITY,
    _SOURCE_REGISTRY,
    _dedup_key,
    _sector_gdelt_query,
    compute_sector_heat_factors,
    desentencize,
    get_sentiment_source,
    reset_sentiment_source,
)


def _doc(**overrides) -> SentimentDocument:
    base = dict(
        as_of=datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc),
        symbol="AAPL",
        source_name="fmp_news",
        text_content="Apple beats earnings expectations",
        raw_sentiment_score=0.6,
    )
    base.update(overrides)
    return SentimentDocument(**base)


class TestSentimentDocument:
    def test_to_audit_row_shape(self):
        doc = _doc(author_handle="someone")
        row = doc.to_audit_row()
        assert row["symbol"] == "AAPL"
        assert row["source_name"] == "fmp_news"
        assert row["author_handle"] == "someone"
        assert row["raw_sentiment_score"] == pytest.approx(0.6)


class TestDedupKey:
    def test_same_inputs_same_hash(self):
        doc = _doc()
        assert _dedup_key(doc, "2026-07-21") == _dedup_key(doc, "2026-07-21")

    def test_different_trading_day_different_hash(self):
        doc = _doc()
        assert _dedup_key(doc, "2026-07-21") != _dedup_key(doc, "2026-07-22")

    def test_different_text_different_hash(self):
        doc1 = _doc(text_content="A")
        doc2 = _doc(text_content="B")
        assert _dedup_key(doc1, "2026-07-21") != _dedup_key(doc2, "2026-07-21")


class TestDesentencize:
    def test_decimal_amount_preserved(self):
        assert "$4.50" in desentencize("Shares rose to $4.50 today.")

    def test_abbreviation_preserved(self):
        result = desentencize("U.S. markets rallied.")
        assert result.startswith("U.S.")

    def test_cashtag_unaffected(self):
        result = desentencize("Buy $AAPL now. Strong signal.")
        assert "$AAPL" in result

    def test_sentence_boundary_periods_become_semicolons(self):
        result = desentencize("First sentence. Second sentence.")
        assert result == "First sentence; Second sentence;"

    def test_multiple_decimals_all_preserved(self):
        result = desentencize("Price moved from $4.50 to $5.25. Big move.")
        assert "$4.50" in result and "$5.25" in result


class TestYahooRSSSource:
    _RSS_XML = b"""<?xml version="1.0"?>
    <rss><channel>
        <item>
            <title>Apple stock surges on strong guidance</title>
            <pubDate>Tue, 21 Jul 2026 14:00:00 GMT</pubDate>
        </item>
    </channel></rss>
    """

    def test_fetch_parses_feed(self):
        src = YahooRSSSource()
        mock_resp = MagicMock()
        mock_resp.content = self._RSS_XML
        mock_resp.raise_for_status = MagicMock()
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            docs = src.fetch("AAPL", datetime(2026, 7, 20, tzinfo=timezone.utc))
        assert len(docs) == 1
        assert docs[0].source_name == "yahoo_rss"
        assert "surges" in docs[0].text_content

    def test_stale_item_filtered_by_since(self):
        src = YahooRSSSource()
        mock_resp = MagicMock()
        mock_resp.content = self._RSS_XML
        mock_resp.raise_for_status = MagicMock()
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            docs = src.fetch("AAPL", datetime(2026, 7, 22, tzinfo=timezone.utc))
        assert docs == []

    def test_network_error_returns_empty(self):
        src = YahooRSSSource()
        with patch("data.sentiment_sources.requests.get", side_effect=RuntimeError("timeout")):
            docs = src.fetch("AAPL", datetime.now(timezone.utc) - timedelta(days=1))
        assert docs == []


class TestGdeltCrossProcessThrottle:
    """New for F8 (docs/module_efficiency_redundancy_audit.md): the GDELT
    throttle previously spaced requests only within THIS process; the other
    two sibling throttles (data/fmp_client.py, data/edgar_fundamentals.py)
    already layered cross_process_throttle.wait_turn on top for
    multi-worktree protection. Mirrors tests/test_fmp_client.py's
    `client_settings` fixture conventions -- state path redirected to
    tmp_path so this test never touches the real machine-shared
    LOCAL_DATA_ROOT/rate_limits/gdelt.state."""

    def test_wait_turn_is_called_when_interval_is_nonzero(self, monkeypatch, tmp_path):
        monkeypatch.setattr(
            sentiment_sources_mod,
            "_gdelt_throttle_state_path_override",
            tmp_path / "gdelt.state",
        )
        calls = []
        monkeypatch.setattr(
            "data.cross_process_throttle.wait_turn",
            lambda path, interval: calls.append((path, interval)),
        )

        sentiment_sources_mod._gdelt_throttle(0.01)

        assert len(calls) == 1
        assert calls[0][0] == tmp_path / "gdelt.state"
        assert calls[0][1] == 0.01

    def test_wait_turn_is_not_called_when_interval_is_zero(self, monkeypatch, tmp_path):
        """The conftest-wide default -- confirms the fast path (root
        conftest.py's _no_gdelt_throttle_in_tests zeroes this for every other
        test in the suite) never pays the cross-process syscall cost."""
        monkeypatch.setattr(
            sentiment_sources_mod,
            "_gdelt_throttle_state_path_override",
            tmp_path / "gdelt.state",
        )
        calls = []
        monkeypatch.setattr(
            "data.cross_process_throttle.wait_turn",
            lambda path, interval: calls.append((path, interval)),
        )

        sentiment_sources_mod._gdelt_throttle(0.0)

        assert calls == []

    def test_state_path_resolves_under_local_data_root_by_default(self, monkeypatch):
        """Without an override, the path is settings.LOCAL_DATA_ROOT-anchored
        -- mirrors data/fmp_client.py::_fmp_throttle_state_path /
        data/edgar_fundamentals.py::_edgar_throttle_state_path exactly.
        The root conftest.py's session baseline sets an override so tests never
        touch the real state file; clear it here to exercise the default."""
        monkeypatch.setattr(sentiment_sources_mod, "_gdelt_throttle_state_path_override", None)
        assert sentiment_sources_mod._gdelt_throttle_state_path_override is None
        path = sentiment_sources_mod._gdelt_throttle_state_path()
        assert path.name == "gdelt.state"
        assert path.parent.name == "rate_limits"


class TestGDELTSource:
    def test_fetch_parses_articles(self):
        # `since` and the mocked "now" must stay within one _CHUNK_DAYS window
        # of each other -- a `since` that drifts more than 7 days behind real
        # wall-clock time would make fetch() issue multiple windowed calls,
        # and this test's mock returns the same fixture article for every
        # call, producing spurious duplicates. Pin "now" instead of using the
        # real clock so this stays deterministic regardless of test-run date.
        src = GDELTSource()
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "articles": [
                {"title": "Apple rallies on new product", "seendate": "20260721T140000Z", "tone": 5.0},
            ]
        }
        fixed_now = datetime(2026, 7, 21, tzinfo=timezone.utc)
        since = datetime(2026, 7, 20, tzinfo=timezone.utc)
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp) as mock_get:
            with patch("data.sentiment_sources.datetime") as mock_dt:
                mock_dt.now.return_value = fixed_now
                mock_dt.strptime = datetime.strptime
                docs = src.fetch("AAPL", since)
        assert mock_get.call_count == 1  # regression guard: single-window call
        assert len(docs) == 1
        assert docs[0].raw_sentiment_score == pytest.approx(0.5)

    def test_tone_clamped_to_bounds(self):
        src = GDELTSource()
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "articles": [
                {"title": "Extreme headline", "seendate": "20260721T140000Z", "tone": 500.0},
            ]
        }
        fixed_now = datetime(2026, 7, 21, tzinfo=timezone.utc)
        since = datetime(2026, 7, 20, tzinfo=timezone.utc)
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp) as mock_get:
            with patch("data.sentiment_sources.datetime") as mock_dt:
                mock_dt.now.return_value = fixed_now
                mock_dt.strptime = datetime.strptime
                docs = src.fetch("AAPL", since)
        assert mock_get.call_count == 1  # regression guard: single-window call
        assert docs[0].raw_sentiment_score == 1.0

    def test_error_returns_empty(self):
        src = GDELTSource()
        with patch("data.sentiment_sources.requests.get", side_effect=RuntimeError("boom")):
            docs = src.fetch("AAPL", datetime.now(timezone.utc) - timedelta(days=1))
        assert docs == []

    def test_historical_backfill_chunks_into_multiple_windows(self):
        """A `since` far in the past (e.g. a 5-month backfill) must issue
        MULTIPLE date-bounded windowed calls, not one 'most recent' call --
        the bug this fix addresses would have silently returned only today's
        newest articles regardless of how far back `since` was."""
        src = GDELTSource()
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"articles": []}
        fixed_now = datetime(2026, 8, 5, tzinfo=timezone.utc)
        since = fixed_now - timedelta(days=35)  # exactly 5 weeks
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp) as mock_get:
            with patch("data.sentiment_sources.datetime") as mock_dt:
                mock_dt.now.return_value = fixed_now
                mock_dt.strptime = datetime.strptime
                src.fetch("AAPL", since)
        # 35 days / 7-day chunks -> exactly 5 windowed calls.
        assert mock_get.call_count == 5

    def test_historical_backfill_windows_use_startdatetime_enddatetime(self):
        src = GDELTSource()
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"articles": []}
        since = datetime.now(timezone.utc) - timedelta(days=10)
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp) as mock_get:
            src.fetch("AAPL", since)
        first_call_params = mock_get.call_args_list[0].kwargs["params"]
        assert "startdatetime" in first_call_params
        assert "enddatetime" in first_call_params
        # GDELT's YYYYMMDDHHMMSS format, not an ISO string.
        assert len(first_call_params["startdatetime"]) == 14
        assert first_call_params["startdatetime"].isdigit()

    def test_one_failed_window_does_not_block_others(self):
        src = GDELTSource()
        good_resp = MagicMock()
        good_resp.raise_for_status = MagicMock()
        good_resp.json.return_value = {
            "articles": [{"title": "Real historical headline", "seendate": "20260601T140000Z", "tone": 1.0}]
        }
        since = datetime.now(timezone.utc) - timedelta(days=21)  # 3 windows
        with patch(
            "data.sentiment_sources.requests.get",
            side_effect=[RuntimeError("window 1 network error"), good_resp, good_resp],
        ):
            docs = src.fetch("AAPL", since)
        assert len(docs) == 2  # windows 2 and 3 both succeeded

    def test_max_windows_safety_cap(self):
        """An absurdly distant `since` must not loop unbounded."""
        src = GDELTSource()
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"articles": []}
        since = datetime.now(timezone.utc) - timedelta(days=3650)  # 10 years
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp) as mock_get:
            src.fetch("AAPL", since)
        # Bounded by GDELT DOC's own searchable window, not 10 years of
        # 7-day windows (review 2026-11-23).
        import math
        expected = math.ceil(GDELTSource._MAX_LOOKBACK_DAYS / GDELTSource._CHUNK_DAYS)
        assert mock_get.call_count == expected <= GDELTSource._MAX_WINDOWS


class TestGoogleNewsRSSSource:
    # item1/item2 are near-duplicates of the same story (different outlet,
    # different casing/whitespace) -- must collapse to one document via
    # fuzzy-title dedup. item3 is a genuinely distinct story.
    _RSS_XML = b"""<?xml version="1.0"?>
    <rss><channel>
        <item>
            <title>Apple Beats Q3 Earnings Expectations</title>
            <pubDate>Tue, 21 Jul 2026 14:00:00 GMT</pubDate>
            <link>https://news.google.com/rss/articles/opaque-token-1</link>
        </item>
        <item>
            <title>apple   beats q3 earnings expectations</title>
            <pubDate>Tue, 21 Jul 2026 15:00:00 GMT</pubDate>
            <link>https://news.google.com/rss/articles/opaque-token-2</link>
        </item>
        <item>
            <title>Apple Unveils New Product Lineup At Event</title>
            <pubDate>Tue, 21 Jul 2026 16:00:00 GMT</pubDate>
            <link>https://news.google.com/rss/articles/opaque-token-3</link>
        </item>
    </channel></rss>
    """

    def _mock_score_headlines(self, headlines, pipeline=None, **kwargs):
        # Deterministic, distinct-enough distributions per headline so
        # tests can assert on score identity/range without hitting FinBERT.
        # Accepts (and ignores) score_headlines()'s real pipeline/batch_size/
        # use_cache kwargs -- a prior signature mismatch here (no `pipeline`
        # param) was silently masked by the fabricated-0.0-on-error fallback
        # this honesty-audit fix removed; without that mask, the mismatch
        # now surfaces as a real, correctly-failing test instead of a
        # fake pass.
        return [{"positive": 0.7, "neutral": 0.1, "negative": 0.2} for _ in headlines]

    def test_fetch_parses_dedups_and_scores(self):
        src = GoogleNewsRSSSource()
        mock_resp = MagicMock()
        mock_resp.content = self._RSS_XML
        mock_resp.raise_for_status = MagicMock()
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                with patch(
                    "signals.news_catalyst.score_headlines",
                    side_effect=self._mock_score_headlines,
                ):
                    docs = src.fetch("AAPL", datetime(2026, 7, 20, tzinfo=timezone.utc))
        # item1/item2 are near-duplicates -> collapse to one; item3 is distinct.
        assert len(docs) == 2
        assert all(d.source_name == "google_news" for d in docs)
        assert all(d.symbol == "AAPL" for d in docs)
        titles = {d.text_content for d in docs}
        assert "Apple Beats Q3 Earnings Expectations" in titles
        assert "Apple Unveils New Product Lineup At Event" in titles

    def test_score_within_bounds(self):
        src = GoogleNewsRSSSource()
        mock_resp = MagicMock()
        mock_resp.content = self._RSS_XML
        mock_resp.raise_for_status = MagicMock()
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                with patch(
                    "signals.news_catalyst.score_headlines",
                    side_effect=self._mock_score_headlines,
                ):
                    docs = src.fetch("AAPL", datetime(2026, 7, 20, tzinfo=timezone.utc))
        assert docs
        for doc in docs:
            assert -1.0 <= doc.raw_sentiment_score <= 1.0

    def test_stale_item_filtered_by_since(self):
        src = GoogleNewsRSSSource()
        mock_resp = MagicMock()
        mock_resp.content = self._RSS_XML
        mock_resp.raise_for_status = MagicMock()
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                with patch(
                    "signals.news_catalyst.score_headlines",
                    side_effect=self._mock_score_headlines,
                ):
                    docs = src.fetch("AAPL", datetime(2026, 7, 22, tzinfo=timezone.utc))
        assert docs == []

    def test_network_error_returns_empty(self):
        src = GoogleNewsRSSSource()
        with patch("data.sentiment_sources.requests.get", side_effect=RuntimeError("timeout")):
            docs = src.fetch("AAPL", datetime.now(timezone.utc) - timedelta(days=1))
        assert docs == []

    def test_scoring_failure_drops_batch_not_fabricated_zero(self):
        """Honesty-audit regression: a score_headlines() failure must drop
        the whole batch (CONSTRAINT #6), never fall back to a fabricated
        all-zero ("neutral") score list (CONSTRAINT #4) -- a 0.0 score is
        indistinguishable from a genuine neutral read."""
        src = GoogleNewsRSSSource()
        mock_resp = MagicMock()
        mock_resp.content = self._RSS_XML
        mock_resp.raise_for_status = MagicMock()
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                with patch(
                    "signals.news_catalyst.score_headlines",
                    side_effect=RuntimeError("scoring backend broke"),
                ):
                    docs = src.fetch("AAPL", datetime(2026, 7, 20, tzinfo=timezone.utc))
        assert docs == []

    def test_score_batch_scoring_failure_returns_empty_list(self):
        with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
            with patch(
                "signals.news_catalyst.score_headlines",
                side_effect=RuntimeError("boom"),
            ):
                scores = GoogleNewsRSSSource._score_batch(["Some headline", "Another headline"])
        assert scores == []

    def test_http_error_returns_empty(self):
        src = GoogleNewsRSSSource()
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = RuntimeError("HTTP 429")
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            docs = src.fetch("AAPL", datetime.now(timezone.utc) - timedelta(days=1))
        assert docs == []

    def test_malformed_xml_returns_empty(self):
        src = GoogleNewsRSSSource()
        mock_resp = MagicMock()
        mock_resp.content = self._RSS_XML
        mock_resp.raise_for_status = MagicMock()
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            with patch("bs4.BeautifulSoup", side_effect=RuntimeError("malformed xml")):
                docs = src.fetch("AAPL", datetime.now(timezone.utc) - timedelta(days=1))
        assert docs == []

    def test_query_includes_lookback_window(self):
        src = GoogleNewsRSSSource()
        mock_resp = MagicMock()
        mock_resp.content = b"<rss><channel></channel></rss>"
        mock_resp.raise_for_status = MagicMock()
        with patch("settings.settings.GOOGLE_NEWS_LOOKBACK_WINDOW", "1d"):
            with patch("data.sentiment_sources.requests.get", return_value=mock_resp) as mock_get:
                src.fetch("AAPL", datetime.now(timezone.utc) - timedelta(days=1))
        params = mock_get.call_args.kwargs["params"]
        assert params["q"] == "AAPL stock when:1d"
        assert params["hl"] == "en-US"
        assert params["gl"] == "US"
        assert params["ceid"] == "US:en"

    def test_empty_feed_returns_empty(self):
        src = GoogleNewsRSSSource()
        mock_resp = MagicMock()
        mock_resp.content = b"<rss><channel></channel></rss>"
        mock_resp.raise_for_status = MagicMock()
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            docs = src.fetch("AAPL", datetime.now(timezone.utc) - timedelta(days=1))
        assert docs == []

    def test_fuzzy_dedup_helper_collapses_near_duplicates(self):
        candidates = [
            {"title": "Apple Beats Q3 Earnings Expectations", "as_of": datetime.now(timezone.utc)},
            {"title": "apple   beats q3 earnings expectations", "as_of": datetime.now(timezone.utc)},
            {"title": "Totally different unrelated headline text", "as_of": datetime.now(timezone.utc)},
        ]
        deduped = GoogleNewsRSSSource._fuzzy_dedup(candidates)
        assert len(deduped) == 2

    def test_registered_in_source_registry(self):
        assert _SOURCE_REGISTRY.get("google_news") is GoogleNewsRSSSource

    def test_registered_in_source_priority(self):
        assert "google_news" in _SOURCE_PRIORITY

    def test_not_in_default_sentiment_sources(self):
        from settings import settings as _settings
        default_sources = [n.strip() for n in _settings.SENTIMENT_SOURCES.split(",")]
        assert "google_news" not in default_sources


class TestEdgarSource:
    def test_no_user_agent_returns_empty(self):
        src = EdgarSource()
        with patch("settings.settings.EDGAR_USER_AGENT", ""):
            docs = src.fetch("AAPL", datetime.now(timezone.utc) - timedelta(days=1))
        assert docs == []

    def test_fetch_filters_to_8k_only(self):
        src = EdgarSource()
        mock_tickers_resp = MagicMock()
        mock_tickers_resp.raise_for_status = MagicMock()
        mock_tickers_resp.json.return_value = {
            "0": {"ticker": "AAPL", "cik_str": 320193},
        }
        mock_submissions_resp = MagicMock()
        mock_submissions_resp.raise_for_status = MagicMock()
        mock_submissions_resp.json.return_value = {
            "filings": {"recent": {
                "form": ["8-K", "10-Q"],
                "filingDate": ["2026-07-21", "2026-07-15"],
                "primaryDocDescription": ["Material event", "Quarterly report"],
            }}
        }
        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"):
            with patch(
                "data.sentiment_sources.requests.get",
                side_effect=[mock_tickers_resp, mock_submissions_resp],
            ):
                docs = src.fetch("AAPL", datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert len(docs) == 1
        assert docs[0].text_content == "Material event"

    def test_unknown_ticker_returns_empty(self):
        src = EdgarSource()
        mock_tickers_resp = MagicMock()
        mock_tickers_resp.raise_for_status = MagicMock()
        mock_tickers_resp.json.return_value = {"0": {"ticker": "MSFT", "cik_str": 789019}}
        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"):
            with patch("data.sentiment_sources.requests.get", return_value=mock_tickers_resp):
                docs = src.fetch("ZZZZ", datetime.now(timezone.utc) - timedelta(days=1))
        assert docs == []

    def test_error_returns_empty(self):
        src = EdgarSource()
        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"):
            with patch("data.sentiment_sources.requests.get", side_effect=RuntimeError("boom")):
                docs = src.fetch("AAPL", datetime.now(timezone.utc) - timedelta(days=1))
        assert docs == []

    @staticmethod
    def _sec_responses(url, *args, **kwargs):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        if url == EdgarSource._TICKERS_URL:
            resp.json.return_value = {
                str(i): {"ticker": t, "cik_str": 1000 + i}
                for i, t in enumerate(["AAPL", "MSFT", "NVDA", "AMZN", "META", "TSLA"])
            }
        else:
            resp.json.return_value = {"filings": {"recent": {
                "form": [], "filingDate": [], "primaryDocDescription": [],
            }}}
        return resp

    def test_every_sec_request_goes_through_the_shared_edgar_throttle(self):
        """Regression (bug sweep 2026-11, data layer, F5): the always-on 8-K
        path sent its company_tickers.json and data.sec.gov submissions
        requests with no throttle at all (only the opt-in EFTS and filing-text
        paths called edgar_fundamentals._throttle), despite the class docstring
        and CLAUDE.md's one-limiter-per-host rule. SEC's ~10 req/s budget is
        per IP across every EDGAR endpoint, so each request must take a turn."""
        events = []

        def _get(url, *args, **kwargs):
            events.append(("get", url))
            return self._sec_responses(url)

        src = EdgarSource()
        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"), \
                patch("settings.settings.EDGAR_FULLTEXT_ENABLED", False), \
                patch("data.edgar_fundamentals._throttle", side_effect=lambda: events.append(("throttle",))), \
                patch("data.sentiment_sources.requests.get", side_effect=_get):
            src.fetch("AAPL", datetime.now(timezone.utc) - timedelta(days=1))
            src.fetch("MSFT", datetime.now(timezone.utc) - timedelta(days=1))

        gets = [i for i, e in enumerate(events) if e[0] == "get"]
        assert len(gets) == 3  # tickers once (cached), then one submissions per symbol
        for i in gets:
            assert i > 0 and events[i - 1] == ("throttle",), events

    def test_concurrent_first_fetches_download_the_ticker_map_once(self):
        """Same sweep: the lazy ticker->CIK map had no lock, and NewsCatalyst
        fans fetch_and_archive out over a thread pool, so W workers each
        downloaded the multi-MB company_tickers.json on a cold source."""
        import threading
        import time as _time

        ticker_downloads = []

        def _get(url, *args, **kwargs):
            if url == EdgarSource._TICKERS_URL:
                ticker_downloads.append(url)
                _time.sleep(0.05)
            return self._sec_responses(url)

        src = EdgarSource()
        symbols = ["AAPL", "MSFT", "NVDA", "AMZN", "META", "TSLA"]
        barrier = threading.Barrier(len(symbols))

        def _worker(sym):
            barrier.wait()
            src.fetch(sym, datetime.now(timezone.utc) - timedelta(days=1))

        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"), \
                patch("settings.settings.EDGAR_FULLTEXT_ENABLED", False), \
                patch("data.edgar_fundamentals._throttle"), \
                patch("data.sentiment_sources.requests.get", side_effect=_get):
            threads = [threading.Thread(target=_worker, args=(s,)) for s in symbols]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=10)

        assert len(ticker_downloads) == 1


class TestEdgarFullTextSearch:
    """EDGAR full-text search (EFTS) + 10-K/10-Q body-text ingestion --
    opt-in additions to EdgarSource, gated by settings.EDGAR_FULLTEXT_ENABLED
    (default False). All HTTP calls are monkeypatched; no real network."""

    _TICKERS_RESP = {"0": {"ticker": "AAPL", "cik_str": 320193}}
    _EMPTY_SUBMISSIONS = {"filings": {"recent": {"form": [], "filingDate": [], "primaryDocDescription": []}}}

    def _mock_tickers_resp(self):
        m = MagicMock()
        m.raise_for_status = MagicMock()
        m.json.return_value = self._TICKERS_RESP
        return m

    def _mock_submissions_resp(self, payload=None):
        m = MagicMock()
        m.raise_for_status = MagicMock()
        m.json.return_value = payload if payload is not None else self._EMPTY_SUBMISSIONS
        return m

    def test_disabled_by_default_leaves_8k_only_behavior_unchanged(self):
        """Regression: EDGAR_FULLTEXT_ENABLED=False (the default) must be a
        complete no-op -- no EFTS call is ever issued, and the 8-K
        submissions-feed docs are identical to pre-feature behavior."""
        src = EdgarSource()
        submissions_payload = {
            "filings": {"recent": {
                "form": ["8-K"],
                "filingDate": ["2026-07-21"],
                "primaryDocDescription": ["Material event"],
            }}
        }
        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"):
            with patch("settings.settings.EDGAR_FULLTEXT_ENABLED", False):
                with patch(
                    "data.sentiment_sources.requests.get",
                    side_effect=[self._mock_tickers_resp(), self._mock_submissions_resp(submissions_payload)],
                ) as mock_get:
                    docs = src.fetch("AAPL", datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert len(docs) == 1
        assert docs[0].text_content == "Material event"
        assert mock_get.call_count == 2  # tickers + submissions ONLY -- no EFTS call

    def test_efts_path_uses_uppercase_latest(self):
        """SEC's full-text search index 404s on a lowercase path -- the
        constant itself must carry the uppercase '/LATEST/' segment.

        Asserts an exact match (not a substring ``in`` check) against the
        expected URL: a substring check is CodeQL-flagged as "incomplete
        URL substring sanitization" even against a hardcoded, non-attacker-
        controlled class constant like this one -- exact-match/startswith
        avoids the false positive while asserting something strictly
        stronger.
        """
        parsed = urlparse(EdgarSource._FULLTEXT_URL)
        assert parsed.hostname == "efts.sec.gov"
        assert parsed.path == "/LATEST/search-index"

    def test_form_type_filter_passed_to_efts(self):
        src = EdgarSource()
        mock_efts_resp = MagicMock()
        mock_efts_resp.raise_for_status = MagicMock()
        mock_efts_resp.json.return_value = {"hits": {"hits": []}}

        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"):
            with patch("settings.settings.EDGAR_FULLTEXT_ENABLED", True):
                with patch("settings.settings.EDGAR_FULLTEXT_FORMS", "10-K,8-K"):
                    with patch("data.edgar_fundamentals._throttle"):
                        with patch(
                            "data.sentiment_sources.requests.get",
                            side_effect=[self._mock_tickers_resp(), self._mock_submissions_resp(), mock_efts_resp],
                        ) as mock_get:
                            src.fetch("AAPL", datetime(2026, 7, 1, tzinfo=timezone.utc))
        efts_call = mock_get.call_args_list[2]
        assert efts_call.args[0] == EdgarSource._FULLTEXT_URL
        assert efts_call.kwargs["params"]["forms"] == "10-K,8-K"

    def test_fulltext_search_ingests_10k_body_and_scores_in_batch(self, monkeypatch):
        """Full-text search parse success + 10-K body ingestion + chunk-
        token-limit splitting + batched scoring (PR417's score_headlines),
        all in one call rather than per-chunk."""
        # EdgarSource.fetch asks for the FinBERT pipeline before it calls the
        # (patched) score_headlines; unpatched, this loaded the real model.
        monkeypatch.setattr("signals.news_catalyst._get_finbert_pipeline", lambda: None)
        src = EdgarSource()
        mock_efts_resp = MagicMock()
        mock_efts_resp.raise_for_status = MagicMock()
        mock_efts_resp.json.return_value = {
            "hits": {"hits": [
                {
                    "_id": "0000320193-24-000123:aapl-20241101.htm",
                    "_source": {
                        "form": "10-K",
                        "file_date": "2026-07-15",
                        "display_names": ["Apple Inc. (AAPL)"],
                    },
                }
            ]}
        }
        mock_filing_resp = MagicMock()
        mock_filing_resp.raise_for_status = MagicMock()
        mock_filing_resp.text = " ".join(f"word{i}" for i in range(10))  # 10 tokens

        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"):
            with patch("settings.settings.EDGAR_FULLTEXT_ENABLED", True):
                with patch("settings.settings.EDGAR_FULLTEXT_FORMS", "10-K,10-Q"):
                    with patch("settings.settings.EDGAR_FULLTEXT_CHUNK_TOKENS", 4):
                        with patch("data.edgar_fundamentals._throttle"):
                            with patch(
                                "data.sentiment_sources.requests.get",
                                side_effect=[
                                    self._mock_tickers_resp(), self._mock_submissions_resp(),
                                    mock_efts_resp, mock_filing_resp,
                                ],
                            ) as mock_get:
                                with patch(
                                    "signals.news_catalyst.score_headlines",
                                    return_value=[
                                        {"positive": 0.7, "neutral": 0.2, "negative": 0.1},
                                        {"positive": 0.7, "neutral": 0.2, "negative": 0.1},
                                        {"positive": 0.7, "neutral": 0.2, "negative": 0.1},
                                    ],
                                ) as mock_score:
                                    docs = src.fetch("AAPL", datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert mock_get.call_count == 4  # tickers + submissions + efts + filing doc
        # 10 tokens chunked at 4/chunk -> 3 chunks -> 3 documents
        assert len(docs) == 3
        assert all(d.source_name == "edgar" for d in docs)
        assert all(d.symbol == "AAPL" for d in docs)
        assert all(d.raw_sentiment_score == pytest.approx(0.6) for d in docs)  # 0.7 - 0.1
        mock_score.assert_called_once()
        scored_texts = mock_score.call_args[0][0]
        assert len(scored_texts) == 3
        assert all(len(t.split()) <= 4 for t in scored_texts)

    def test_chunk_text_splits_at_token_limit(self):
        text = " ".join(f"word{i}" for i in range(25))
        chunks = EdgarSource._chunk_text(text, 10)
        assert len(chunks) == 3
        assert len(chunks[0].split()) == 10
        assert len(chunks[1].split()) == 10
        assert len(chunks[2].split()) == 5
        assert " ".join(chunks) == text  # no content lost/reordered

    def test_chunk_text_empty_input_returns_empty_list(self):
        assert EdgarSource._chunk_text("", 10) == []
        assert EdgarSource._chunk_text("   ", 10) == []

    def test_efts_http_error_degrades_to_empty_without_losing_8k_docs(self):
        """CONSTRAINT #6: an EFTS failure must degrade to [] for that piece
        of work, never raise, and never wipe out the always-on 8-K docs
        the always-on submissions-feed path already collected."""
        src = EdgarSource()
        submissions_payload = {
            "filings": {"recent": {
                "form": ["8-K"],
                "filingDate": ["2026-07-21"],
                "primaryDocDescription": ["Material event"],
            }}
        }
        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"):
            with patch("settings.settings.EDGAR_FULLTEXT_ENABLED", True):
                with patch("data.edgar_fundamentals._throttle"):
                    with patch(
                        "data.sentiment_sources.requests.get",
                        side_effect=[
                            self._mock_tickers_resp(), self._mock_submissions_resp(submissions_payload),
                            RuntimeError("EFTS unreachable"),
                        ],
                    ):
                        docs = src.fetch("AAPL", datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert len(docs) == 1
        assert docs[0].text_content == "Material event"

    def test_malformed_efts_json_degrades_to_empty(self):
        src = EdgarSource()
        mock_efts_resp = MagicMock()
        mock_efts_resp.raise_for_status = MagicMock()
        mock_efts_resp.json.return_value = {"unexpected": "shape"}  # no "hits" key at all

        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"):
            with patch("settings.settings.EDGAR_FULLTEXT_ENABLED", True):
                with patch("data.edgar_fundamentals._throttle"):
                    with patch(
                        "data.sentiment_sources.requests.get",
                        side_effect=[self._mock_tickers_resp(), self._mock_submissions_resp(), mock_efts_resp],
                    ):
                        docs = src.fetch("AAPL", datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert docs == []

    def test_missing_filing_text_is_skipped_not_scored_as_stand_in(self, monkeypatch):
        """f0027: a filing whose body text can't be fetched (HTTP error) is
        skipped -- never scored as a synthesized "<entity> <form> filing"."""
        # EdgarSource.fetch asks for the FinBERT pipeline before it calls the
        # (patched) score_headlines; unpatched, this loaded the real model.
        monkeypatch.setattr("signals.news_catalyst._get_finbert_pipeline", lambda: None)
        src = EdgarSource()
        mock_efts_resp = MagicMock()
        mock_efts_resp.raise_for_status = MagicMock()
        mock_efts_resp.json.return_value = {
            "hits": {"hits": [
                {
                    "_id": "0000320193-24-000123:aapl-20241101.htm",
                    "_source": {
                        "form": "10-K",
                        "file_date": "2026-07-15",
                        "display_names": ["Apple Inc. (AAPL)"],
                    },
                }
            ]}
        }
        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"):
            with patch("settings.settings.EDGAR_FULLTEXT_ENABLED", True):
                with patch("data.edgar_fundamentals._throttle"):
                    with patch(
                        "data.sentiment_sources.requests.get",
                        side_effect=[
                            self._mock_tickers_resp(), self._mock_submissions_resp(),
                            mock_efts_resp, RuntimeError("filing doc fetch failed"),
                        ],
                    ):
                        with patch(
                            "signals.news_catalyst.score_headlines",
                            return_value=[{"positive": 0.1, "neutral": 0.8, "negative": 0.1}],
                        ):
                            docs = src.fetch("AAPL", datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert docs == []

    def test_fulltext_timestamp_derived_from_official_file_date_not_fetch_time(self, monkeypatch):
        """Leakage-safety proof (mirrors tests/test_sentiment_pit_lookahead.py's
        style): a filing's as_of must come from EFTS's OFFICIAL file_date
        field, never from wall-clock fetch time -- proved here by mocking
        'now' to a date months after the filing and asserting the resulting
        document is still stamped with the filing's own date, not 'now'."""
        # EdgarSource.fetch asks for the FinBERT pipeline before it calls the
        # (patched) score_headlines; unpatched, this loaded the real 400+ MB
        # model (4-25 s) just to hand it to a stub. Nothing here depends on
        # the model: the timestamps never touch scoring.
        monkeypatch.setattr("signals.news_catalyst._get_finbert_pipeline", lambda: None)
        src = EdgarSource()
        mock_efts_resp = MagicMock()
        mock_efts_resp.raise_for_status = MagicMock()
        filed_date = "2026-03-02"
        mock_efts_resp.json.return_value = {
            "hits": {"hits": [
                {
                    "_id": "0000320193-26-000009:aapl-20260302.htm",
                    "_source": {
                        "form": "10-Q",
                        "file_date": filed_date,
                        "display_names": ["Apple Inc. (AAPL)"],
                    },
                }
            ]}
        }
        mock_filing_resp = MagicMock()
        mock_filing_resp.raise_for_status = MagicMock()
        mock_filing_resp.text = "quarterly results body text"
        fixed_fetch_time = datetime(2026, 9, 1, tzinfo=timezone.utc)  # months AFTER the filing

        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"):
            with patch("settings.settings.EDGAR_FULLTEXT_ENABLED", True):
                with patch("data.edgar_fundamentals._throttle"):
                    with patch(
                        "data.sentiment_sources.requests.get",
                        side_effect=[
                            self._mock_tickers_resp(), self._mock_submissions_resp(),
                            mock_efts_resp, mock_filing_resp,
                        ],
                    ):
                        with patch(
                            "signals.news_catalyst.score_headlines",
                            return_value=[{"positive": 0.1, "neutral": 0.8, "negative": 0.1}],
                        ):
                            with patch("data.sentiment_sources.datetime") as mock_dt:
                                mock_dt.now.return_value = fixed_fetch_time
                                mock_dt.strptime = datetime.strptime
                                docs = src.fetch("AAPL", datetime(2026, 1, 1, tzinfo=timezone.utc))
        assert len(docs) == 1
        # f0028: date-only file_date -> 20:00 ET (EST, UTC-5) on that date.
        assert docs[0].as_of == datetime(2026, 3, 3, 1, 0, tzinfo=timezone.utc)
        assert docs[0].as_of != fixed_fetch_time  # the actual leakage proof


class TestEdgarFilingStampLookahead:
    """f0028: date-only EDGAR dates were stamped 00:00 UTC (= 19:00/20:00 ET on
    the PREVIOUS day), making a filing visible before it was public."""

    def test_date_only_is_stamped_after_et_close_on_that_day(self):
        from data.sentiment_sources import _edgar_filing_stamp

        winter = _edgar_filing_stamp("2026-01-15")
        summer = _edgar_filing_stamp("2026-07-15")
        assert winter == datetime(2026, 1, 16, 1, 0, tzinfo=timezone.utc)  # 20:00 EST
        assert summer == datetime(2026, 7, 16, 0, 0, tzinfo=timezone.utc)  # 20:00 EDT
        # never before the filing day's close in New York
        et = ZoneInfo("America/New_York")
        assert winter.astimezone(et).date().isoformat() == "2026-01-15"
        assert summer.astimezone(et).date().isoformat() == "2026-07-15"

    def test_acceptance_datetime_wins_when_present(self):
        """The acceptance stamp replaces the conservative 20:00 ET date-only
        stamp; its wall clock is read as the later of ET and UTC (br001), so
        13:05:33 is 13:05:33 EDT = 17:05:33 UTC."""
        from data.sentiment_sources import _edgar_filing_stamp

        assert _edgar_filing_stamp("2026-07-15", "2026-07-15T13:05:33.000Z") == datetime(
            2026, 7, 15, 17, 5, 33, tzinfo=timezone.utc
        )

    @pytest.mark.parametrize(
        "acceptance, expected_utc",
        [
            # 8-K accepted 16:05 ET after the close (EDT, UTC-4): the feed's
            # "16:05Z" read as UTC would be 12:05 ET, inside the session.
            ("2026-07-15T16:05:00.000Z", datetime(2026, 7, 15, 20, 5, tzinfo=timezone.utc)),
            # Same in winter (EST, UTC-5).
            ("2026-01-15T16:05:00.000Z", datetime(2026, 1, 15, 21, 5, tzinfo=timezone.utc)),
            # Late evening ET wall clock: the ET reading crosses into the next
            # UTC day and still wins.
            ("2026-07-15T22:30:00.000Z", datetime(2026, 7, 16, 2, 30, tzinfo=timezone.utc)),
        ],
    )
    def test_acceptance_stamp_never_precedes_publication(self, acceptance, expected_utc):
        """br001: acceptanceDateTime's timezone is unverified (SEC index pages
        show ET). The stamp is the LATER of the wall clock read as ET and as
        UTC, so a post-close 8-K can never be stamped inside that session."""
        from data.sentiment_sources import _edgar_filing_stamp

        stamp = _edgar_filing_stamp(acceptance[:10], acceptance)
        assert stamp == expected_utc
        wall = datetime.strptime(acceptance[:19], "%Y-%m-%dT%H:%M:%S")
        as_utc = wall.replace(tzinfo=timezone.utc)
        as_et = wall.replace(tzinfo=ZoneInfo("America/New_York"))
        assert stamp >= as_utc and stamp >= as_et
        # a 16:05 acceptance is after the 16:00 ET close whichever reading is true
        if acceptance[11:16] == "16:05":
            assert stamp.astimezone(ZoneInfo("America/New_York")).hour >= 16

    def test_unparseable_is_none(self):
        from data.sentiment_sources import _edgar_filing_stamp

        assert _edgar_filing_stamp(None) is None
        assert _edgar_filing_stamp("07/15/2026") is None

    def test_8k_doc_not_visible_before_it_was_public(self):
        """Perturbation: an 8-K filed 2026-07-21 must not be returned for a
        window that ends the evening of 2026-07-20 ET (the old 00:00 UTC stamp
        would have placed it at 20:00 ET on 07-20)."""
        src = EdgarSource()

        def _get(url, *a, **k):
            r = MagicMock()
            r.raise_for_status = MagicMock()
            if url == EdgarSource._TICKERS_URL:
                r.json.return_value = {"0": {"ticker": "AAPL", "cik_str": 320193}}
            else:
                r.json.return_value = {"filings": {"recent": {
                    "form": ["8-K"], "filingDate": ["2026-07-21"],
                    "primaryDocDescription": ["Material event"],
                }}}
            return r

        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"), \
             patch("settings.settings.EDGAR_FULLTEXT_ENABLED", False), \
             patch("data.edgar_fundamentals._throttle"), \
             patch("data.sentiment_sources.requests.get", side_effect=_get):
            docs = src.fetch("AAPL", datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert len(docs) == 1
        et = ZoneInfo("America/New_York")
        assert docs[0].as_of.astimezone(et).date().isoformat() == "2026-07-21"
        assert docs[0].as_of > datetime(2026, 7, 21, 4, 0, tzinfo=timezone.utc)  # > midnight ET


class TestEdgarFulltextNoSynthesizedText:
    """f0027: EFTS hits with no body (and non-10-K/Q forms) used to be scored
    as the made-up text "<entity> <form> filing"."""

    def test_8k_hit_is_not_scored_as_placeholder(self, monkeypatch):
        monkeypatch.setattr("signals.news_catalyst._get_finbert_pipeline", lambda: None)
        src = EdgarSource()
        efts = MagicMock()
        efts.raise_for_status = MagicMock()
        efts.json.return_value = {"hits": {"hits": [{
            "_id": "0000320193-26-000001:x.htm",
            "_source": {"form": "8-K", "file_date": "2026-07-15",
                        "display_names": ["Apple Inc. (AAPL)"]},
        }]}}
        tickers = MagicMock()
        tickers.raise_for_status = MagicMock()
        tickers.json.return_value = {"0": {"ticker": "AAPL", "cik_str": 320193}}
        subs = MagicMock()
        subs.raise_for_status = MagicMock()
        subs.json.return_value = {"filings": {"recent": {
            "form": [], "filingDate": [], "primaryDocDescription": []}}}
        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"), \
             patch("settings.settings.EDGAR_FULLTEXT_ENABLED", True), \
             patch("settings.settings.EDGAR_FULLTEXT_FORMS", "8-K,10-K"), \
             patch("data.edgar_fundamentals._throttle"), \
             patch("data.sentiment_sources.requests.get",
                   side_effect=[tickers, subs, efts]), \
             patch("signals.news_catalyst.score_headlines") as mock_score:
            docs = src.fetch("AAPL", datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert docs == []
        mock_score.assert_not_called()


class TestCompositeSentimentSource:
    def test_build_enabled_sources_respects_setting(self):
        with patch("settings.settings.SENTIMENT_SOURCES", "fmp_news,gdelt"):
            composite = CompositeSentimentSource()
        assert set(composite._sources.keys()) == {"fmp_news", "gdelt"}

    def test_unknown_source_name_skipped(self):
        with patch("settings.settings.SENTIMENT_SOURCES", "fmp_news,not_a_real_source"):
            composite = CompositeSentimentSource()
        assert set(composite._sources.keys()) == {"fmp_news"}

    def test_fetch_all_merges_and_dedups(self):
        source_a = MagicMock()
        source_a.fetch.return_value = [_doc(source_name="a", text_content="same text")]
        source_b = MagicMock()
        source_b.fetch.return_value = [_doc(source_name="a", text_content="same text")]  # exact dup

        composite = CompositeSentimentSource(sources={"a": source_a, "b": source_b})
        docs = composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert len(docs) == 1  # deduped

    def test_fetch_all_one_source_failing_does_not_block_others(self):
        good = MagicMock()
        good.fetch.return_value = [_doc()]
        bad = MagicMock()
        bad.fetch.side_effect = RuntimeError("boom")

        composite = CompositeSentimentSource(sources={"good": good, "bad": bad})
        docs = composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert len(docs) == 1

    def test_backpressure_sheds_lower_priority_sources(self):
        fmp_news_mock = MagicMock()
        fmp_news_mock.fetch.return_value = [_doc(source_name="fmp_news")]
        gnews_mock = MagicMock()
        gnews_mock.fetch.return_value = [_doc(source_name="google_news")]

        composite = CompositeSentimentSource(sources={"fmp_news": fmp_news_mock, "google_news": gnews_mock})
        with patch("settings.settings.SENTIMENT_MAX_DOCUMENTS_PER_CYCLE", 1):
            docs = composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        # fmp_news (higher priority) fills the budget; google_news is shed.
        assert len(docs) == 1
        assert docs[0].source_name == "fmp_news"
        gnews_mock.fetch.assert_not_called()

    def test_reset_cycle_clears_budget_counter(self):
        fmp_news_mock = MagicMock()
        fmp_news_mock.fetch.return_value = [_doc(source_name="fmp_news")]

        composite = CompositeSentimentSource(sources={"fmp_news": fmp_news_mock})
        with patch("settings.settings.SENTIMENT_MAX_DOCUMENTS_PER_CYCLE", 1):
            composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
            assert composite._documents_this_cycle == 1
            composite.reset_cycle()
            assert composite._documents_this_cycle == 0

    def test_fetch_and_archive_writes_when_enabled(self):
        fmp_news_mock = MagicMock()
        fmp_news_mock.fetch.return_value = [_doc()]
        composite = CompositeSentimentSource(sources={"fmp_news": fmp_news_mock})

        mock_store_instance = MagicMock()
        mock_store_cls = MagicMock(return_value=mock_store_instance)
        with patch("settings.settings.SENTIMENT_AUDIT_ENABLED", True):
            with patch("data.historical_store.HistoricalStore", mock_store_cls):
                composite.fetch_and_archive("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        mock_store_instance.save_sentiment_documents.assert_called_once()

    def test_fetch_and_archive_skips_when_disabled(self):
        fmp_news_mock = MagicMock()
        fmp_news_mock.fetch.return_value = [_doc()]
        composite = CompositeSentimentSource(sources={"fmp_news": fmp_news_mock})

        mock_store_cls = MagicMock()
        with patch("settings.settings.SENTIMENT_AUDIT_ENABLED", False):
            with patch("data.historical_store.HistoricalStore", mock_store_cls):
                composite.fetch_and_archive("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        mock_store_cls.assert_not_called()

    def test_archive_failure_never_propagates(self):
        """CONSTRAINT #6: an archive failure must never raise."""
        mock_store_cls = MagicMock(side_effect=RuntimeError("db unavailable"))
        with patch("settings.settings.SENTIMENT_AUDIT_ENABLED", True):
            with patch("data.historical_store.HistoricalStore", mock_store_cls):
                CompositeSentimentSource._archive([_doc()])  # must not raise

    def test_archive_threads_remaining_seconds_into_score_documents(self):
        """Sentiment Pipeline Phase 2 PR2: _archive() must forward
        remaining_seconds to signals.credibility.score_documents() so its
        optional LLM-verification step can bound itself by the same
        per-cycle wall-clock budget."""
        mock_store_instance = MagicMock()
        mock_score_documents = MagicMock(return_value=[])
        with patch("settings.settings.SENTIMENT_AUDIT_ENABLED", True), \
             patch("data.historical_store.HistoricalStore", return_value=mock_store_instance), \
             patch("signals.credibility.score_documents", mock_score_documents):
            CompositeSentimentSource._archive([_doc()], remaining_seconds=12.5)
        mock_score_documents.assert_called_once()
        _, kwargs = mock_score_documents.call_args
        assert kwargs.get("remaining_seconds") == 12.5

    def test_archive_default_remaining_seconds_is_none(self):
        mock_store_instance = MagicMock()
        mock_score_documents = MagicMock(return_value=[])
        with patch("settings.settings.SENTIMENT_AUDIT_ENABLED", True), \
             patch("data.historical_store.HistoricalStore", return_value=mock_store_instance), \
             patch("signals.credibility.score_documents", mock_score_documents):
            CompositeSentimentSource._archive([_doc()])
        _, kwargs = mock_score_documents.call_args
        assert kwargs.get("remaining_seconds") is None

    def test_fetch_and_archive_derives_remaining_seconds_from_cycle_deadline(self):
        """fetch_and_archive() must compute remaining_seconds from the
        instance's own _cycle_deadline (set by reset_cycle()) rather than
        always passing None."""
        fmp_news_mock = MagicMock()
        fmp_news_mock.fetch.return_value = [_doc()]
        composite = CompositeSentimentSource(sources={"fmp_news": fmp_news_mock})
        composite.reset_cycle()  # sets _cycle_deadline in the future

        captured = {}

        def _fake_archive(docs, remaining_seconds=None):
            captured["remaining_seconds"] = remaining_seconds

        with patch.object(composite, "_archive", side_effect=_fake_archive):
            composite.fetch_and_archive("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))

        assert captured["remaining_seconds"] is not None
        assert captured["remaining_seconds"] > 0

    def test_fetch_and_archive_remaining_seconds_none_without_reset_cycle(self):
        """No reset_cycle() call -> no _cycle_deadline -> remaining_seconds
        stays None (the LLM-verification step then only bounds itself by
        the max-calls budget)."""
        fmp_news_mock = MagicMock()
        fmp_news_mock.fetch.return_value = [_doc()]
        composite = CompositeSentimentSource(sources={"fmp_news": fmp_news_mock})

        captured = {}

        def _fake_archive(docs, remaining_seconds=None):
            captured["remaining_seconds"] = remaining_seconds

        with patch.object(composite, "_archive", side_effect=_fake_archive):
            composite.fetch_and_archive("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))

        assert captured["remaining_seconds"] is None


class TestCrossSourceDedup:
    """Sentiment/news-scoring audit finding #1: ``_dedup_key`` alone only
    catches a duplicate WITHIN one source (its hash includes ``source_name``).
    ``fetch_all()`` must also catch the same underlying story reported by two
    DIFFERENT sources (e.g. Yahoo RSS and Google News both carrying an
    identical wire headline), or it double-counts in the credibility-weighted
    sentiment aggregate."""

    def test_identical_story_from_two_sources_is_deduped(self):
        source_a = MagicMock()
        source_a.fetch.return_value = [
            _doc(source_name="yahoo_rss", text_content="Apple beats Q3 earnings expectations")
        ]
        source_b = MagicMock()
        source_b.fetch.return_value = [
            _doc(source_name="google_news", text_content="Apple beats Q3 earnings expectations")
        ]
        composite = CompositeSentimentSource(
            sources={"yahoo_rss": source_a, "google_news": source_b}
        )
        docs = composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert len(docs) == 1
        # yahoo_rss precedes google_news in _SOURCE_PRIORITY -- its copy wins.
        assert docs[0].source_name == "yahoo_rss"

    def test_near_identical_story_from_two_sources_is_deduped_via_jaccard(self):
        """Different outlets often re-title/re-case the same wire story --
        the fuzzy-title pass (normalize + Jaccard) must catch this even
        though the raw text differs and the exact-hash check would not."""
        source_a = MagicMock()
        source_a.fetch.return_value = [
            _doc(source_name="yahoo_rss", text_content="Apple Beats Q3 Earnings Expectations")
        ]
        source_b = MagicMock()
        source_b.fetch.return_value = [
            _doc(source_name="google_news", text_content="apple   beats q3 earnings expectations")
        ]
        composite = CompositeSentimentSource(
            sources={"yahoo_rss": source_a, "google_news": source_b}
        )
        docs = composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert len(docs) == 1

    def test_distinct_stories_from_two_sources_are_not_deduped(self):
        source_a = MagicMock()
        source_a.fetch.return_value = [
            _doc(source_name="yahoo_rss", text_content="Apple beats Q3 earnings expectations")
        ]
        source_b = MagicMock()
        source_b.fetch.return_value = [
            _doc(
                source_name="google_news",
                text_content="Apple announces new product lineup at fall event",
            )
        ]
        composite = CompositeSentimentSource(
            sources={"yahoo_rss": source_a, "google_news": source_b}
        )
        docs = composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert len(docs) == 2

    def test_same_story_different_trading_day_is_not_deduped(self):
        """Coverage of the same story on two different days is real,
        distinct coverage -- the cross-source pass must be scoped per
        trading_day, not applied globally."""
        source_a = MagicMock()
        source_a.fetch.return_value = [
            _doc(
                source_name="yahoo_rss",
                text_content="Apple beats Q3 earnings expectations",
                as_of=datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc),
            )
        ]
        source_b = MagicMock()
        source_b.fetch.return_value = [
            _doc(
                source_name="google_news",
                text_content="Apple beats Q3 earnings expectations",
                as_of=datetime(2026, 7, 31, 14, 0, tzinfo=timezone.utc),
            )
        ]
        composite = CompositeSentimentSource(
            sources={"yahoo_rss": source_a, "google_news": source_b}
        )
        docs = composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert len(docs) == 2

    def test_cross_source_duplicate_does_not_consume_document_budget(self):
        """A detected cross-source duplicate must not count against the
        per-cycle document budget -- otherwise it could wrongly crowd out a
        genuinely distinct document from a later, lower-priority source."""
        fmp_news_mock = MagicMock()
        fmp_news_mock.fetch.return_value = [
            _doc(source_name="fmp_news", text_content="Apple beats Q3 earnings expectations")
        ]
        edgar_mock = MagicMock()
        edgar_mock.fetch.return_value = [
            # Same story as fmp_news's, different source -- a cross-source dup.
            _doc(source_name="edgar", text_content="Apple beats Q3 earnings expectations")
        ]
        yahoo_mock = MagicMock()
        yahoo_mock.fetch.return_value = [
            _doc(
                source_name="yahoo_rss",
                text_content="Apple announces new product lineup at fall event",
            )
        ]
        composite = CompositeSentimentSource(
            sources={"fmp_news": fmp_news_mock, "edgar": edgar_mock, "yahoo_rss": yahoo_mock}
        )
        with patch("settings.settings.SENTIMENT_MAX_DOCUMENTS_PER_CYCLE", 2):
            docs = composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        texts = {d.text_content for d in docs}
        assert texts == {
            "Apple beats Q3 earnings expectations",
            "Apple announces new product lineup at fall event",
        }


class TestBackpressureHardening:
    """Wall-clock ceiling + per-source circuit breaker -- closes the gap a
    per-request timeout alone leaves open (one slow/unreachable source could
    otherwise stack its timeout across every remaining symbol with no
    overall bound on the cycle)."""

    def test_circuit_breaker_trips_after_threshold_consecutive_failures(self):
        flaky = MagicMock()
        flaky.fetch.side_effect = RuntimeError("connection timed out")
        composite = CompositeSentimentSource(sources={"flaky": flaky})
        composite.reset_cycle()

        with patch("settings.settings.SENTIMENT_CIRCUIT_BREAKER_THRESHOLD", 3):
            for _ in range(3):
                composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
            assert flaky.fetch.call_count == 3
            # 4th call: breaker tripped, source skipped entirely (no new fetch call).
            composite.fetch_all("MSFT", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
            assert flaky.fetch.call_count == 3

    def test_circuit_breaker_resets_on_success(self):
        """A success in between failures resets the CONSECUTIVE streak, so
        two failures either side of a success never trips a threshold=3
        breaker (only 3-in-a-row would)."""
        source = MagicMock()
        source.fetch.side_effect = [
            RuntimeError("boom"),  # streak=1
            RuntimeError("boom"),  # streak=2
            [],                    # success -- streak resets to 0
            RuntimeError("boom"),  # streak=1
            RuntimeError("boom"),  # streak=2, still not tripped
        ]
        composite = CompositeSentimentSource(sources={"flaky": source})
        composite.reset_cycle()

        with patch("settings.settings.SENTIMENT_CIRCUIT_BREAKER_THRESHOLD", 3):
            for symbol in ["A", "B", "C", "D", "E"]:
                composite.fetch_all(symbol, since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert source.fetch.call_count == 5  # never tripped -- the success reset the streak
        assert "flaky" not in composite._tripped_sources

    def test_wall_clock_deadline_skips_remaining_fetches(self):
        source = MagicMock()
        source.fetch.return_value = []
        composite = CompositeSentimentSource(sources={"slow": source})
        with patch("settings.settings.SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE", -1.0):
            composite.reset_cycle()  # deadline already in the past
            composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        source.fetch.assert_not_called()

    def test_no_deadline_set_without_reset_cycle(self):
        """A composite that never had reset_cycle() called (e.g. direct test
        usage) must not silently apply a stale/zero deadline."""
        source = MagicMock()
        source.fetch.return_value = []
        composite = CompositeSentimentSource(sources={"a": source})
        composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        source.fetch.assert_called_once()

    def test_reset_cycle_clears_circuit_breaker_and_deadline(self):
        source = MagicMock()
        source.fetch.side_effect = RuntimeError("boom")
        composite = CompositeSentimentSource(sources={"flaky": source})

        # First cycle: a healthy (non-expired) deadline so the circuit
        # breaker actually gets a chance to trip, isolated from the
        # wall-clock check.
        with patch("settings.settings.SENTIMENT_CIRCUIT_BREAKER_THRESHOLD", 1):
            with patch("settings.settings.SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE", 60.0):
                composite.reset_cycle()
                composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert "flaky" in composite._tripped_sources

        # Second cycle: reset_cycle() must clear the tripped-source set and
        # the wall-clock deadline, so a now-healthy source is called again.
        source.fetch.side_effect = None
        source.fetch.return_value = []
        with patch("settings.settings.SENTIMENT_INGESTION_MAX_SECONDS_PER_CYCLE", 60.0):
            composite.reset_cycle()
            composite.fetch_all("AAPL", since=datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert "flaky" not in composite._tripped_sources
        source.fetch.assert_called_with("AAPL", datetime(2026, 7, 1, tzinfo=timezone.utc))


class TestSingleton:
    def test_get_sentiment_source_returns_same_instance(self):
        reset_sentiment_source()
        try:
            a = get_sentiment_source()
            b = get_sentiment_source()
            assert a is b
        finally:
            reset_sentiment_source()

    def test_reset_sentiment_source_forces_new_instance(self):
        reset_sentiment_source()
        try:
            a = get_sentiment_source()
            reset_sentiment_source()
            b = get_sentiment_source()
            assert a is not b
        finally:
            reset_sentiment_source()


# ---------------------------------------------------------------------------
# Sector Heat Factor -- GDELTVolumeSource / compute_sector_heat_factors
# ---------------------------------------------------------------------------

class TestGDELTVolumeSource:
    def test_fetch_daily_counts_parses_timeline(self):
        src = GDELTVolumeSource()
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "timeline": [{
                "series": "timelinevol",
                "data": [
                    {"date": "20260719000000", "value": 3.0},
                    {"date": "20260720000000", "value": 5.0},
                ],
            }]
        }
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            counts = src.fetch_daily_counts(
                query="Technology sector stocks",
                since=datetime(2026, 7, 19, tzinfo=timezone.utc),
                until=datetime(2026, 7, 20, 23, 0, tzinfo=timezone.utc),
            )
        assert counts == {"2026-07-19": 3.0, "2026-07-20": 5.0}

    def test_sums_subdaily_points_into_same_calendar_day(self):
        src = GDELTVolumeSource()
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "timeline": [{
                "data": [
                    {"date": "20260720060000", "value": 2.0},
                    {"date": "20260720180000", "value": 3.0},
                ],
            }]
        }
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            counts = src.fetch_daily_counts(
                query="q", since=datetime(2026, 7, 20, tzinfo=timezone.utc),
                until=datetime(2026, 7, 21, tzinfo=timezone.utc),
            )
        assert counts == {"2026-07-20": 5.0}

    def test_error_returns_empty(self):
        src = GDELTVolumeSource()
        with patch("data.sentiment_sources.requests.get", side_effect=RuntimeError("boom")):
            counts = src.fetch_daily_counts("q", since=datetime.now(timezone.utc) - timedelta(days=1))
        assert counts == {}

    def test_malformed_timeline_returns_empty(self):
        src = GDELTVolumeSource()
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"timeline": "not-a-list-of-dicts"}
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            counts = src.fetch_daily_counts("q", since=datetime.now(timezone.utc) - timedelta(days=1))
        assert counts == {}

    def test_empty_timeline_returns_empty(self):
        src = GDELTVolumeSource()
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"timeline": []}
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            counts = src.fetch_daily_counts("q", since=datetime.now(timezone.utc) - timedelta(days=1))
        assert counts == {}

    def test_unparseable_point_is_skipped_not_fatal(self):
        src = GDELTVolumeSource()
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "timeline": [{
                "data": [
                    {"date": "not-a-date", "value": 1.0},
                    {"date": "20260720000000", "value": 4.0},
                ],
            }]
        }
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp):
            counts = src.fetch_daily_counts(
                query="q", since=datetime(2026, 7, 19, tzinfo=timezone.utc),
                until=datetime(2026, 7, 21, tzinfo=timezone.utc),
            )
        assert counts == {"2026-07-20": 4.0}

    def test_parse_timeline_date_accepts_documented_formats(self):
        assert GDELTVolumeSource._parse_timeline_date("20260720140000") is not None
        assert GDELTVolumeSource._parse_timeline_date("20260720T140000Z") is not None
        assert GDELTVolumeSource._parse_timeline_date("2026-07-20") is not None
        assert GDELTVolumeSource._parse_timeline_date("garbage") is None
        assert GDELTVolumeSource._parse_timeline_date("") is None


class TestSectorGdeltQuery:
    def test_query_contains_quoted_sector_name(self):
        assert '"Technology"' in _sector_gdelt_query("Technology")
        assert "sector stocks" in _sector_gdelt_query("Technology")


class TestComputeSectorHeatFactors:
    def test_disabled_returns_empty_with_no_network_call(self):
        with patch("settings.settings.SECTOR_HEAT_ENABLED", False):
            with patch("data.sentiment_sources.requests.get") as mock_get:
                result = compute_sector_heat_factors(["Technology", "Energy"])
        assert result == {}
        mock_get.assert_not_called()

    def test_empty_sectors_returns_empty(self):
        with patch("settings.settings.SECTOR_HEAT_ENABLED", True):
            with patch("data.sentiment_sources.requests.get") as mock_get:
                result = compute_sector_heat_factors([])
        assert result == {}
        mock_get.assert_not_called()

    def test_gaussian_smoothing_matches_known_output(self):
        """Deterministic input series -> the smoothed 'today' value must
        match scipy.ndimage.gaussian_filter1d computed independently in this
        test (not merely 'is a float')."""
        import numpy as np
        from scipy.ndimage import gaussian_filter1d

        raw_series = [1.0, 2.0, 3.0, 10.0, 4.0, 3.0, 2.0]  # a spike on day 4
        expected = float(gaussian_filter1d(np.asarray(raw_series), sigma=1.5)[-1])

        fake_source = MagicMock()
        fake_source.fetch_daily_counts.return_value = {
            f"2026-07-{14 + i:02d}": v for i, v in enumerate(raw_series)
        }
        with patch("settings.settings.SECTOR_HEAT_ENABLED", True), \
             patch("settings.settings.SECTOR_HEAT_SMOOTHING_SIGMA", 1.5), \
             patch("settings.settings.SECTOR_HEAT_LOOKBACK_DAYS", 7), \
             patch("data.sentiment_sources.GDELTVolumeSource", return_value=fake_source):
            result = compute_sector_heat_factors(["Technology"])

        assert result == {"Technology": pytest.approx(expected)}

    def test_one_call_per_distinct_sector_bounded(self):
        """Exactly one fetch_daily_counts() call per distinct sector -- never
        one per ticker, and never a duplicate call for a repeated sector
        name."""
        fake_source = MagicMock()
        fake_source.fetch_daily_counts.return_value = {"2026-07-20": 5.0}
        sectors = ["Technology", "Technology", "Energy", "Healthcare", "", None, "Unknown"]
        with patch("settings.settings.SECTOR_HEAT_ENABLED", True), \
             patch("data.sentiment_sources.GDELTVolumeSource", return_value=fake_source):
            compute_sector_heat_factors(sectors)
        # 7 raw entries collapse to 3 distinct real sectors -> 3 calls.
        assert fake_source.fetch_daily_counts.call_count == 3

    def test_sector_failure_does_not_block_others(self):
        fake_source = MagicMock()
        fake_source.fetch_daily_counts.side_effect = [
            RuntimeError("boom"), {"2026-07-20": 5.0},
        ]
        with patch("settings.settings.SECTOR_HEAT_ENABLED", True), \
             patch("data.sentiment_sources.GDELTVolumeSource", return_value=fake_source):
            result = compute_sector_heat_factors(["Energy", "Technology"])
        assert set(result.keys()) == {"Technology"}

    def test_sector_with_empty_series_excluded_not_fabricated(self):
        fake_source = MagicMock()
        fake_source.fetch_daily_counts.return_value = {}
        with patch("settings.settings.SECTOR_HEAT_ENABLED", True), \
             patch("data.sentiment_sources.GDELTVolumeSource", return_value=fake_source):
            result = compute_sector_heat_factors(["Technology"])
        assert result == {}

    def test_unknown_sector_never_queried(self):
        fake_source = MagicMock()
        fake_source.fetch_daily_counts.return_value = {"2026-07-20": 5.0}
        with patch("settings.settings.SECTOR_HEAT_ENABLED", True), \
             patch("data.sentiment_sources.GDELTVolumeSource", return_value=fake_source):
            compute_sector_heat_factors(["Unknown", "unknown", ""])
        fake_source.fetch_daily_counts.assert_not_called()


def test_unknown_sentiment_source_warns_once_and_names_the_valid_ones(monkeypatch, caplog):
    """Review 2026-11-23: the live SENTIMENT_SOURCES listed `reddit`, which has
    no client, and the warning repeated every cycle."""
    import logging

    from data import sentiment_sources as ss
    from settings import settings as _settings

    monkeypatch.setattr(_settings, "SENTIMENT_SOURCES", "yahoo_rss,reddit")
    monkeypatch.setattr(ss, "_UNKNOWN_SOURCES_WARNED", set())
    caplog.set_level(logging.WARNING, logger="data.sentiment_sources")
    first = ss.CompositeSentimentSource._build_enabled_sources()
    ss.CompositeSentimentSource._build_enabled_sources()
    msgs = [r.getMessage() for r in caplog.records if "unknown source" in r.getMessage()]
    assert len(msgs) == 1 and "'reddit'" in msgs[0] and "yahoo_rss" in msgs[0]
    assert "reddit" not in first


# ---------------------------------------------------------------------------
# Bug sweep 2026-11 (data layer), group C: P1 / P5 / P6
# ---------------------------------------------------------------------------


def test_get_sentiment_source_concurrent_first_access_builds_one_instance(monkeypatch):
    """Regression (P1): the check-then-set singleton was unlocked, so racing
    first callers each built a CompositeSentimentSource and kept only the
    last one (losing the others' caches)."""
    import threading
    import time

    import data.sentiment_sources as ss

    built = []

    class _SlowSource:
        def __init__(self):
            built.append(self)
            time.sleep(0.05)  # widen the window between the check and the set

    ss.reset_sentiment_source()
    monkeypatch.setattr(ss, "CompositeSentimentSource", _SlowSource)
    n = 8
    barrier = threading.Barrier(n)
    got = []

    def _worker():
        barrier.wait()
        got.append(ss.get_sentiment_source())

    threads = [threading.Thread(target=_worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    try:
        assert len(got) == n
        assert len(built) == 1, f"{len(built)} instances built for {n} concurrent first calls"
        assert all(s is got[0] for s in got)
    finally:
        ss.reset_sentiment_source()


class TestEdgar8KBlankDescription:
    """Regression (P5): a blank primaryDocDescription was archived as the
    made-up text "<SYM> 8-K filing" with a lexicon score (CONSTRAINT #4)."""

    @staticmethod
    def _responses(descriptions):
        def _get(url, *args, **kwargs):
            resp = MagicMock()
            resp.raise_for_status = MagicMock()
            if url == EdgarSource._TICKERS_URL:
                resp.json.return_value = {"0": {"ticker": "AAPL", "cik_str": 320193}}
            else:
                resp.json.return_value = {"filings": {"recent": {
                    "form": ["8-K"] * len(descriptions),
                    "filingDate": ["2026-07-21"] * len(descriptions),
                    "primaryDocDescription": list(descriptions),
                }}}
            return resp
        return _get

    def test_blank_description_is_not_archived_as_fabricated_text(self):
        src = EdgarSource()
        with patch("settings.settings.EDGAR_USER_AGENT", "Test test@example.com"), \
             patch("settings.settings.EDGAR_FULLTEXT_ENABLED", False), \
             patch("data.edgar_fundamentals._throttle"), \
             patch("data.sentiment_sources.requests.get",
                   side_effect=self._responses(["", "   ", None, "Material event"])):
            docs = src.fetch("AAPL", datetime(2026, 7, 1, tzinfo=timezone.utc))
        assert [d.text_content for d in docs] == ["Material event"]
        assert not any("8-K filing" in d.text_content for d in docs)


class TestGDELTToneToScore:
    """Regression (P6): a NaN tone clamped to +1.0 (``min(1.0, nan)`` is 1.0)
    and an unparseable tone became a made-up 0.0. Both now fall back to
    headline scoring, the same as a missing tone."""

    @staticmethod
    def _fetch_with_tone(tone):
        src = GDELTSource()
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"articles": [
            {"title": "Apple rallies on new product", "seendate": "20260721T140000Z", "tone": tone},
        ]}
        fixed_now = datetime(2026, 7, 21, tzinfo=timezone.utc)
        since = datetime(2026, 7, 20, tzinfo=timezone.utc)
        with patch("data.sentiment_sources.requests.get", return_value=mock_resp), \
             patch.object(GDELTSource, "_score", staticmethod(lambda text: -0.25)), \
             patch("data.sentiment_sources.datetime") as mock_dt:
            mock_dt.now.return_value = fixed_now
            mock_dt.strptime = datetime.strptime
            return src.fetch("AAPL", since)

    @pytest.mark.parametrize("tone", [float("nan"), "nan", float("inf"), "-inf", "not-a-number", [1]])
    def test_non_finite_or_unparseable_tone_falls_back_to_headline_score(self, tone):
        docs = self._fetch_with_tone(tone)
        assert len(docs) == 1
        assert docs[0].raw_sentiment_score == pytest.approx(-0.25)

    def test_finite_tone_still_scaled_and_clamped(self):
        assert self._fetch_with_tone(5.0)[0].raw_sentiment_score == pytest.approx(0.5)
        assert self._fetch_with_tone(-500.0)[0].raw_sentiment_score == -1.0


class TestSectorHeatDeadlineReview31:
    """Batch review 31, br018: the sector-volume GDELT calls honour a cycle
    deadline, like GDELTSource's artlist walk already did."""

    def test_a_passed_deadline_starts_no_call_and_leaves_the_sector_out(self):
        import time as _time

        fake_source = MagicMock()
        fake_source.fetch_daily_counts.return_value = {"2026-07-20": 5.0}
        with patch("settings.settings.SECTOR_HEAT_ENABLED", True), \
             patch("settings.settings.SECTOR_HEAT_CACHE_TTL_SECONDS", 0.0), \
             patch("data.sentiment_sources.GDELTVolumeSource", return_value=fake_source):
            result = compute_sector_heat_factors(
                ["Energy", "Technology"], deadline=_time.monotonic() - 1.0,
            )
        fake_source.fetch_daily_counts.assert_not_called()
        assert result == {}  # absent = NaN for the cycle, never a made-up value

    def test_the_deadline_reaches_each_call(self):
        import time as _time

        deadline = _time.monotonic() + 600.0
        fake_source = MagicMock()
        fake_source.fetch_daily_counts.return_value = {"2026-07-20": 5.0}
        with patch("settings.settings.SECTOR_HEAT_ENABLED", True), \
             patch("settings.settings.SECTOR_HEAT_CACHE_TTL_SECONDS", 0.0), \
             patch("data.sentiment_sources.GDELTVolumeSource", return_value=fake_source):
            result = compute_sector_heat_factors(["Energy"], deadline=deadline)
        assert set(result) == {"Energy"}
        assert fake_source.fetch_daily_counts.call_args.kwargs["deadline"] == deadline

    def test_fetch_daily_counts_passes_the_deadline_to_gdelt_get(self):
        seen = {}

        def _fake_get(params, *, timeout=None, deadline=None):
            seen["deadline"] = deadline
            raise sentiment_sources_mod.GDELTDeadlineReached("cycle deadline reached")

        with patch("data.sentiment_sources._gdelt_get", side_effect=_fake_get):
            counts = GDELTVolumeSource().fetch_daily_counts(
                "q", since=datetime.now(timezone.utc) - timedelta(days=1), deadline=123.0,
            )
        assert seen["deadline"] == 123.0
        assert counts == {}
