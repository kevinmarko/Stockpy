"""
tests/test_news_catalyst.py
============================
Unit tests for ``signals.news_catalyst`` (Tier 2.4).

All FMP and transformers network calls are monkeypatched; no real
API requests are made.

Coverage
--------
TestLexiconSentiment    — positive, negative, neutral, mixed headlines
TestEarningsProximity   — suppress within 48h, dampen within 7 days, pass beyond
TestScoreHeadline       — FinBERT path, fallback to lexicon, empty headline
TestScoreHeadlinesBatched — batched score_headlines(): softmax shape, batching, fallback
TestScoreHeadlineBackwardCompatibility — _score_headline's pre-batching float contract
TestFinbertScoreCacheLookaheadSafety — content-hash keying carries no lookahead risk
TestScoreHeadlinesCache — content-hash cache dedup + HistoricalStore round-trip
TestSignalCompute       — compute() reads from pre-computed cache; absent → 0.0
TestPreCompute          — batch-fetch populates context fields; no-key → 0.0
TestRegistration        — 'news_catalyst' in global_registry
TestGracefulDegradation — API error → 0.0; all-error batch → no crash
TestEarningsProximityEdge — boundary conditions for the proximity multiplier
TestContextPopulation   — pre_compute writes news_sentiment_scores + earnings_dates
TestRegimeGate          — is_active_in_regime suppression + SignalAggregator wiring
TestFmpOnlyDispatchers — FMP-only dispatcher functions
                          (fetch_company_headlines / fetch_next_earnings_any) and
                          pre_compute()'s FMP-only gate acceptance
"""

import math
import sys
import types
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from typing import Optional
from unittest import mock
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

from dto_models import FundamentalDataDTO, MacroEconomicDTO, MarketBarDTO
from signals.aggregator import SignalAggregator
from signals.base import SignalContext
from signals.news_catalyst import (
    NewsCatalystSignal,
    _content_hash,
    _distribution_to_signed,
    _earnings_proximity_multiplier,
    _fetch_company_headlines_fmp,
    _NEGATIVE_WORDS,
    _POSITIVE_WORDS,
    _lexicon_sentiment,
    _lexicon_softmax,
    _score_headline,
    fetch_company_headlines,
    fetch_next_earnings_any,
    get_symbol_news_catalyst_details,
    score_headlines,
)
from signals.registry import SignalRegistry


@pytest.fixture(autouse=True)
def _mock_multi_source_ingestion(monkeypatch):
    """Prevent every test in this file from making real network calls via
    the Sentiment Pipeline Phase 3/4 multi-source ingestion path --
    NewsCatalystSignal.pre_compute() now unconditionally calls
    data.sentiment_sources.get_sentiment_source() (see
    _run_multi_source_ingestion), independent of headline-provider configuration.
    Without this, Yahoo RSS/GDELT/EDGAR would all be hit for real on
    every pre_compute() call in this file.
    """
    monkeypatch.setattr(
        "data.sentiment_sources.get_sentiment_source", lambda: MagicMock()
    )


@pytest.fixture(autouse=True)
def _reset_news_earnings_rows_cache():
    """Clear the in-process earnings-rows TTL cache around every test so a
    test that patches fetch_earnings_rows never sees another test's rows."""
    from signals.news_catalyst import reset_earnings_rows_cache

    reset_earnings_rows_cache()
    yield
    reset_earnings_rows_cache()


# ===========================================================================
# Helper fixtures
# ===========================================================================

def _make_signal() -> NewsCatalystSignal:
    """Return a fresh signal instance without auto-registration side-effects."""
    s = object.__new__(NewsCatalystSignal)
    s._news_scores = {}
    s._news_archive_scores = {}
    s._earnings_dt = {}
    s._sentiment_credibility = {}
    return s


def _make_context(**kwargs):
    """Minimal SignalContext-like object for testing pre_compute."""
    ctx = types.SimpleNamespace(
        news_sentiment_scores={},
        earnings_dates={},
        **kwargs,
    )
    return ctx


def _make_universe(symbols):
    return pd.DataFrame({"Symbol": symbols})


@contextmanager
def _patched_news_provider(fake):
    """Stand in for the FMP-backed dispatchers with a fake provider.

    ``fake`` is a MagicMock exposing two calls this adapter translates into
    the dispatchers' contracts:

    * ``fake.company_news(symbol, lookback_days)`` -> list of
      ``{"headline": ..., "datetime": ...}`` dicts (or raises, which the real
      dispatcher swallows into ``[]``);
    * ``fake.earnings_dates(symbol)`` -> list of ``YYYY-MM-DD`` strings, of
      which the soonest one within the dispatcher's 24h grace is returned.

    The FMP config gate (FMP_NEWS_ENABLED + FMP_API_KEY) is switched on so
    ``pre_compute`` takes the provider branch. No network is reachable.
    """

    def _headlines(symbol, lookback_days):
        try:
            result = fake.company_news(symbol, lookback_days)
        except Exception:
            return []
        return result if isinstance(result, list) else []

    def _earnings(symbol):
        try:
            dates = fake.earnings_dates(symbol) or []
        except Exception:
            return None
        now_utc = datetime.now(timezone.utc)
        future = []
        for d in dates:
            dt = datetime.fromisoformat(d).replace(tzinfo=timezone.utc)
            if dt >= now_utc - timedelta(hours=24):
                future.append(dt)
        return min(future) if future else None

    with patch("settings.settings.FMP_NEWS_ENABLED", True), \
         patch("settings.settings.FMP_API_KEY", "test_key"), \
         patch("signals.news_catalyst.fetch_company_headlines", side_effect=_headlines), \
         patch("signals.news_catalyst.fetch_next_earnings_any", side_effect=_earnings):
        yield fake


# ===========================================================================
# TestLexiconSentiment
# ===========================================================================

class TestLexiconSentiment:
    def test_positive_headline(self):
        score = _lexicon_sentiment("Company beats earnings expectations and raises guidance")
        assert score > 0

    def test_negative_headline(self):
        # Unambiguous negatives: "crashes", "losses", "fraud", "investigation"
        score = _lexicon_sentiment("Stock crashes as losses mount and fraud investigation widens")
        assert score < 0

    def test_neutral_headline(self):
        score = _lexicon_sentiment("Company reports quarterly financial results")
        assert score == 0.0

    def test_empty_headline(self):
        assert _lexicon_sentiment("") == 0.0

    def test_mixed_headline(self):
        # Equal positive and negative hits → 0
        score = _lexicon_sentiment("record losses and strong gains today")
        # "record" positive, "losses" negative, "strong" positive, "gains" positive
        # That's 3 positive, 1 negative → positive score
        assert isinstance(score, float)
        assert -1.0 <= score <= 1.0

    def test_score_bounds(self):
        for headline in [
            "beat beat beat record rally soar surge jump",
            "miss loss fail bankrupt fraud crash decline",
            "",
        ]:
            score = _lexicon_sentiment(headline)
            assert -1.0 <= score <= 1.0

    @pytest.mark.parametrize(
        ("headline", "expected"),
        [
            ("Company cuts guidance", -1.0),
            ("Company raised guidance", 1.0),
            ("Company raises guidance", 1.0),
            ("Company withdraws guidance", -1.0),
            ("Company issues weak guidance", -1.0),
            ("Stock crashes despite beat", 0.0),
            ("Fed raises rates but cuts discount window", 0.0),
            ("guidance", 0.0),
        ],
    )
    def test_guidance_and_verb_headlines(self, headline, expected):
        # "guidance" sat in both lists, which softened or cancelled the verb.
        assert _lexicon_sentiment(headline) == pytest.approx(expected)

    @pytest.mark.parametrize("word", ["raises", "surges", "rallies", "soars", "jumps"])
    def test_positive_verb_forms(self, word):
        assert _lexicon_sentiment(word) == 1.0

    @pytest.mark.parametrize(
        "word", ["withdraws", "falls", "plunges", "drops", "crashes", "declines", "slumps"]
    )
    def test_negative_verb_forms(self, word):
        assert _lexicon_sentiment(word) == -1.0

    def test_word_lists_do_not_overlap(self):
        assert _POSITIVE_WORDS & _NEGATIVE_WORDS == set()


# ===========================================================================
# TestEarningsProximity
# ===========================================================================

class TestEarningsProximity:
    NOW = datetime(2026, 6, 26, 12, 0, tzinfo=timezone.utc)

    def test_no_earnings_returns_one(self):
        m = _earnings_proximity_multiplier(None, self.NOW, 48.0, 7.0)
        assert m == 1.0

    def test_suppress_within_48h(self):
        soon = self.NOW + timedelta(hours=24)
        m = _earnings_proximity_multiplier(soon, self.NOW, 48.0, 7.0)
        assert m == 0.0

    def test_suppress_exactly_at_boundary(self):
        at_boundary = self.NOW + timedelta(hours=48)
        m = _earnings_proximity_multiplier(at_boundary, self.NOW, 48.0, 7.0)
        assert m == 0.0

    def test_dampen_within_7_days(self):
        mid = self.NOW + timedelta(days=4)
        m = _earnings_proximity_multiplier(mid, self.NOW, 48.0, 7.0)
        assert m == 0.5

    def test_full_signal_beyond_7_days(self):
        far = self.NOW + timedelta(days=10)
        m = _earnings_proximity_multiplier(far, self.NOW, 48.0, 7.0)
        assert m == 1.0

    def test_post_earnings_within_24h_dampened(self):
        recent = self.NOW - timedelta(hours=12)
        m = _earnings_proximity_multiplier(recent, self.NOW, 48.0, 7.0)
        assert m == 0.5

    def test_post_earnings_beyond_24h_full(self):
        old = self.NOW - timedelta(hours=36)
        m = _earnings_proximity_multiplier(old, self.NOW, 48.0, 7.0)
        assert m == 1.0

    def test_custom_thresholds(self):
        # Custom suppress=24h, dampen=3 days
        now = self.NOW
        m_suppress = _earnings_proximity_multiplier(now + timedelta(hours=12), now, 24.0, 3.0)
        m_dampen = _earnings_proximity_multiplier(now + timedelta(hours=48), now, 24.0, 3.0)
        m_full = _earnings_proximity_multiplier(now + timedelta(days=4), now, 24.0, 3.0)
        assert m_suppress == 0.0
        assert m_dampen == 0.5
        assert m_full == 1.0


# ===========================================================================
# TestScoreHeadline
# ===========================================================================

class TestScoreHeadline:
    """_score_headline() is now a thin, cache-bypassing wrapper around the
    batched score_headlines() -- the fake pipelines below return the full
    3-class softmax (a list-of-lists, one list of label/score dicts per
    input) that a real ``top_k=None`` FinBERT pipeline call would produce,
    matching score_headlines()'s calling convention (see TestScoreHeadline
    BackwardCompatibility for the float-contract-unchanged proof)."""

    def test_empty_headline_returns_zero(self):
        assert _score_headline("", None) == 0.0
        assert _score_headline("", MagicMock()) == 0.0

    def test_lexicon_fallback_when_no_pipeline(self):
        score = _score_headline("Company beats expectations", None)
        assert score > 0

    def test_finbert_positive(self):
        fake_pipeline = MagicMock(return_value=[[
            {"label": "positive", "score": 0.95},
            {"label": "neutral", "score": 0.03},
            {"label": "negative", "score": 0.02},
        ]])
        score = _score_headline("Revenue surges 30%", fake_pipeline)
        # positive - negative net probability mass
        assert abs(score - (0.95 - 0.02)) < 1e-6

    def test_finbert_negative(self):
        fake_pipeline = MagicMock(return_value=[[
            {"label": "negative", "score": 0.88},
            {"label": "neutral", "score": 0.09},
            {"label": "positive", "score": 0.03},
        ]])
        score = _score_headline("Company faces bankruptcy", fake_pipeline)
        assert abs(score - (0.03 - 0.88)) < 1e-6

    def test_finbert_neutral(self):
        fake_pipeline = MagicMock(return_value=[[
            {"label": "neutral", "score": 0.70},
            {"label": "positive", "score": 0.16},
            {"label": "negative", "score": 0.14},
        ]])
        score = _score_headline("Company releases report", fake_pipeline)
        assert abs(score - (0.16 - 0.14)) < 1e-6

    def test_finbert_error_falls_back_to_lexicon(self):
        broken_pipeline = MagicMock(side_effect=RuntimeError("model error"))
        score = _score_headline("record profits and strong growth", broken_pipeline)
        # Falls back to lexicon — should be positive
        assert score > 0

    def test_finbert_malformed_result_falls_back_to_lexicon(self):
        """A pipeline that doesn't return the expected shape (e.g. the old
        single-label dict, not a list of per-class dicts) must degrade to
        the lexicon rather than raise."""
        odd_pipeline = MagicMock(return_value=[{"label": "positive", "score": 0.95}])
        score = _score_headline("record profits and strong growth", odd_pipeline)
        assert score > 0  # lexicon fallback, still positive

    def test_score_clamped_to_bounds(self):
        # The score should always be in [-1, +1]
        for pipeline in [None]:
            for h in ["beat gain profit", "miss loss fraud"]:
                s = _score_headline(h, pipeline)
                assert -1.0 <= s <= 1.0


# ===========================================================================
# TestScoreHeadlinesBatched
# ===========================================================================

class TestScoreHeadlinesBatched:
    """score_headlines() -- the new batched scoring entry point."""

    def test_empty_list_returns_empty(self):
        assert score_headlines([]) == []

    def test_returns_full_softmax_dicts(self):
        result = score_headlines(
            ["Company beats expectations"], pipeline=None, use_cache=False
        )
        assert len(result) == 1
        dist = result[0]
        assert set(dist.keys()) == {"positive", "neutral", "negative"}
        assert all(isinstance(v, float) for v in dist.values())

    def test_order_and_count_preserved_lexicon_path(self):
        headlines = [
            "Company beats and surges",
            "Company misses and plunges",
            "Company issues quarterly report",
        ]
        result = score_headlines(headlines, pipeline=None, use_cache=False)
        assert len(result) == len(headlines)
        for headline, dist in zip(headlines, result):
            assert dist == pytest.approx(_lexicon_softmax(headline))

    def test_pipeline_none_uses_lexicon_for_every_headline(self):
        headlines = ["record profits", "steep losses", "no news"]
        result = score_headlines(headlines, pipeline=None, use_cache=False)
        for headline, dist in zip(headlines, result):
            assert dist == pytest.approx(_lexicon_softmax(headline))

    def test_batch_size_is_respected(self):
        headlines = [f"headline number {i} beats" for i in range(10)]
        observed_batch_sizes = []

        def fake_pipeline(batch, **kwargs):
            observed_batch_sizes.append(len(batch))
            return [
                [
                    {"label": "positive", "score": 0.9},
                    {"label": "neutral", "score": 0.05},
                    {"label": "negative", "score": 0.05},
                ]
                for _ in batch
            ]

        score_headlines(headlines, pipeline=fake_pipeline, batch_size=4, use_cache=False)
        assert observed_batch_sizes == [4, 4, 2]

    def test_default_batch_size_from_settings(self):
        headlines = [f"h{i}" for i in range(5)]
        observed_batch_sizes = []

        def fake_pipeline(batch, **kwargs):
            observed_batch_sizes.append(len(batch))
            return [
                [
                    {"label": "neutral", "score": 1.0},
                    {"label": "positive", "score": 0.0},
                    {"label": "negative", "score": 0.0},
                ]
                for _ in batch
            ]

        with patch("settings.settings.FINBERT_BATCH_SIZE", 2):
            score_headlines(headlines, pipeline=fake_pipeline, use_cache=False)
        assert observed_batch_sizes == [2, 2, 1]

    def test_order_preserved_finbert_path(self):
        headlines = ["Stock surges", "Company misses", "Neutral update"]

        def fake_pipeline(batch, **kwargs):
            out = []
            for text in batch:
                if "surges" in text:
                    out.append([
                        {"label": "positive", "score": 0.9},
                        {"label": "neutral", "score": 0.05},
                        {"label": "negative", "score": 0.05},
                    ])
                elif "misses" in text:
                    out.append([
                        {"label": "negative", "score": 0.8},
                        {"label": "neutral", "score": 0.15},
                        {"label": "positive", "score": 0.05},
                    ])
                else:
                    out.append([
                        {"label": "neutral", "score": 0.9},
                        {"label": "positive", "score": 0.05},
                        {"label": "negative", "score": 0.05},
                    ])
            return out

        result = score_headlines(headlines, pipeline=fake_pipeline, use_cache=False)
        assert result[0]["positive"] == pytest.approx(0.9)
        assert result[1]["negative"] == pytest.approx(0.8)
        assert result[2]["neutral"] == pytest.approx(0.9)

    def test_pipeline_exception_falls_back_to_lexicon_for_whole_batch(self):
        def broken_pipeline(batch, **kwargs):
            raise RuntimeError("model crashed")

        headlines = ["beat strong growth", "miss and fraud"]
        result = score_headlines(headlines, pipeline=broken_pipeline, use_cache=False)
        for headline, dist in zip(headlines, result):
            assert dist == pytest.approx(_lexicon_softmax(headline))

    def test_malformed_pipeline_output_length_falls_back_to_lexicon(self):
        """A pipeline returning the wrong number of results (shape mismatch)
        must degrade to the lexicon rather than mis-align results."""
        def short_pipeline(batch, **kwargs):
            return [[{"label": "positive", "score": 1.0}]]  # only 1 result for N inputs

        headlines = ["beat strong growth", "miss and fraud", "steady quarter"]
        result = score_headlines(headlines, pipeline=short_pipeline, use_cache=False)
        for headline, dist in zip(headlines, result):
            assert dist == pytest.approx(_lexicon_softmax(headline))


# ===========================================================================
# TestScoreHeadlineBackwardCompatibility
# ===========================================================================

class TestScoreHeadlineBackwardCompatibility:
    """Proves _score_headline() keeps its pre-batching contract: same
    signature, same float ∈ [-1, 1] return type — even though it is now a
    thin wrapper around the batched score_headlines(). Existing callers
    (data/sentiment_sources.py's several ``_score()`` helpers, which always
    pass pipeline=None) are unaffected."""

    def test_lexicon_path_matches_raw_lexicon_score_exactly(self):
        headline = "Company beats earnings expectations and raises guidance"
        expected = _lexicon_sentiment(headline)
        actual = _score_headline(headline, None)
        assert actual == pytest.approx(expected)

    def test_returns_a_plain_float(self):
        result = _score_headline("Stock crashes amid fraud probe", None)
        assert isinstance(result, float)
        assert -1.0 <= result <= 1.0

    def test_round_trips_through_score_headlines_for_a_single_item(self):
        """_score_headline(h, p) must equal
        _distribution_to_signed(score_headlines([h], pipeline=p)[0]) —
        i.e. it is genuinely just a thin wrapper, not a parallel
        implementation that could silently drift from the batched path."""
        headline = "Company beats and posts record profits"
        direct = _score_headline(headline, None)
        via_batch = _distribution_to_signed(
            score_headlines([headline], pipeline=None, use_cache=False)[0]
        )
        assert direct == pytest.approx(via_batch)

    def test_gdelt_style_caller_contract_unchanged(self):
        """Mirrors data/sentiment_sources.py's GDELTSource._score() (and the
        other _score() helpers), which all call
        `_score_headline(text, None)` — always the lexicon path."""
        text = "Company beats and posts record profits"
        score = _score_headline(text, None)
        assert isinstance(score, float)
        assert -1.0 <= score <= 1.0


# ===========================================================================
# TestFinbertScoreCacheLookaheadSafety
# ===========================================================================

class TestFinbertScoreCacheLookaheadSafety:
    """The finbert_score_cache is keyed on a SHA-256 hash of headline TEXT,
    not a date/cycle — this is deliberate and carries no lookahead risk
    (see the DDL comment in data/historical_store.py and the
    score_headlines()/_content_hash() docstrings). These tests establish
    the reasoning explicitly, in this codebase's house style for
    caching + point-in-time-discipline proofs (mirroring
    tests/test_sentiment_pit_lookahead.py)."""

    def test_content_hash_is_pure_function_of_text(self):
        """Same text -> same key, independent of when it is computed."""
        h1 = _content_hash("Apple beats earnings")
        h2 = _content_hash("Apple beats earnings")
        assert h1 == h2

    def test_different_text_gets_different_hash(self):
        assert _content_hash("Apple beats earnings") != _content_hash("Apple misses earnings")

    def test_lookup_cannot_surface_a_headline_this_cycle_never_fetched(self, tmp_path):
        """A cache HIT can only occur for text a caller actually hashed and
        looked up itself -- there is no mechanism for a lookup keyed by one
        headline's hash to return a DIFFERENT (e.g. not-yet-seen /
        future-cycle) headline's score. Even pre-seeding the cache with a
        score for text a 'later cycle' will eventually see cannot leak into
        an earlier cycle's read of unrelated text, because the lookup key is
        a hash of the text ITSELF, not a date or sequence number."""
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "lookahead.db"))
        future_headline = "Company announces blowout Q4 results"
        future_hash = _content_hash(future_headline)
        store.save_finbert_scores(
            {future_hash: {"positive": 0.99, "neutral": 0.0, "negative": 0.01}}
        )

        this_cycle_headline = "Company reports a routine operational update"
        result = store.get_finbert_score(_content_hash(this_cycle_headline))
        assert result is None  # distinct content -> distinct key -> no accidental hit

    def test_identical_text_reread_later_is_the_same_valid_score(self, tmp_path):
        """The flip side: once THIS cycle has legitimately scored and cached
        a headline, an IDENTICAL headline appearing in a later cycle's
        lookback window is correctly served the same score -- this is the
        intended cache hit, not a leak, since the text (and therefore the
        deterministic score) has not changed."""
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "identical.db"))
        headline = "Company beats and raises full-year guidance"
        h = _content_hash(headline)
        store.save_finbert_scores(
            {h: {"positive": 0.8, "neutral": 0.15, "negative": 0.05}}
        )
        # A later cycle asking about the SAME text gets the SAME score.
        result = store.get_finbert_score(_content_hash(headline))
        assert result == pytest.approx({"positive": 0.8, "neutral": 0.15, "negative": 0.05})


# ===========================================================================
# TestScoreHeadlinesCache
# ===========================================================================

class TestScoreHeadlinesCache:
    """score_headlines()'s content-hash cache: dedup across repeat calls and
    HistoricalStore round-trip persistence."""

    def _patched_store(self, tmp_path, monkeypatch, name="cache.db"):
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / name))
        monkeypatch.setattr(
            "data.historical_store.HistoricalStore", lambda *a, **kw: store
        )
        return store

    def test_repeated_headline_scored_once_via_finbert(self, tmp_path, monkeypatch):
        self._patched_store(tmp_path, monkeypatch)
        call_count = {"n": 0}

        def fake_pipeline(batch, **kwargs):
            call_count["n"] += 1
            return [
                [
                    {"label": "positive", "score": 0.9},
                    {"label": "neutral", "score": 0.05},
                    {"label": "negative", "score": 0.05},
                ]
                for _ in batch
            ]

        headline = "Company beats and raises full-year guidance"
        first = score_headlines([headline], pipeline=fake_pipeline)
        second = score_headlines([headline], pipeline=fake_pipeline)

        assert call_count["n"] == 1  # second call was a cache hit
        assert first[0] == pytest.approx(second[0])

    def test_lexicon_fallback_is_not_cached(self, tmp_path, monkeypatch):
        """Audit f0209: only FinBERT scores are cached; the lexicon fallback is
        recomputed (a different scorer must never be served as FinBERT)."""
        self._patched_store(tmp_path, monkeypatch)
        headline = "Company beats and raises full-year guidance"

        with patch(
            "signals.news_catalyst._lexicon_sentiment", wraps=_lexicon_sentiment
        ) as spy:
            first = score_headlines([headline], pipeline=None)
            second = score_headlines([headline], pipeline=None)

        assert spy.call_count == 2  # nothing was cached
        assert first[0] == pytest.approx(second[0])

    def test_two_distinct_headlines_both_scored(self, tmp_path, monkeypatch):
        self._patched_store(tmp_path, monkeypatch)
        call_count = {"n": 0}

        def fake_pipeline(batch, **kwargs):
            call_count["n"] += len(batch)
            return [
                [
                    {"label": "positive", "score": 0.7},
                    {"label": "neutral", "score": 0.2},
                    {"label": "negative", "score": 0.1},
                ]
                for _ in batch
            ]

        score_headlines(["headline one beats"], pipeline=fake_pipeline)
        score_headlines(["headline two beats"], pipeline=fake_pipeline)
        assert call_count["n"] == 2  # two distinct headlines, both cache misses

    def test_cache_disabled_setting_never_constructs_store(self):
        headline = "Company beats and raises full-year guidance"
        with patch("settings.settings.FINBERT_SCORE_CACHE_ENABLED", False):
            with patch("data.historical_store.HistoricalStore") as mock_cls:
                score_headlines([headline], pipeline=None)
        mock_cls.assert_not_called()

    def test_historical_store_disabled_never_constructs_store(self):
        headline = "Company beats and raises full-year guidance"
        with patch("settings.settings.HISTORICAL_STORE_ENABLED", False):
            with patch("data.historical_store.HistoricalStore") as mock_cls:
                score_headlines([headline], pipeline=None)
        mock_cls.assert_not_called()

    def test_use_cache_false_never_constructs_store(self):
        headline = "Company beats and raises full-year guidance"
        with patch("data.historical_store.HistoricalStore") as mock_cls:
            score_headlines([headline], pipeline=None, use_cache=False)
        mock_cls.assert_not_called()

    def test_cache_store_unavailable_degrades_to_fresh_scoring(self):
        """CONSTRAINT #6: a broken cache store must never raise out of
        score_headlines(); it must simply score fresh instead."""
        headline = "Company beats and raises full-year guidance"
        with patch(
            "data.historical_store.HistoricalStore",
            side_effect=RuntimeError("db unavailable"),
        ):
            result = score_headlines([headline], pipeline=None)  # must not raise
        assert result[0] == pytest.approx(_lexicon_softmax(headline))


class TestHistoricalStoreFinbertScoreCache:
    """data/historical_store.py's finbert_score_cache table -- DDL, round
    trip, and dead-letter behavior (mirrors
    tests/test_historical_store_news_history.py's style for the sibling
    news_history table)."""

    def test_table_created_on_init(self, tmp_path):
        import sqlite3
        from contextlib import closing
        from data.historical_store import HistoricalStore

        db = str(tmp_path / "finbert.db")
        HistoricalStore(db_path=db)
        with closing(sqlite3.connect(db)) as conn, conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name='finbert_score_cache'"
            ).fetchone()
        assert row is not None

    def test_round_trip(self, tmp_path):
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "finbert2.db"))
        h = _content_hash("Some headline text")
        store.save_finbert_scores(
            {h: {"positive": 0.7, "neutral": 0.2, "negative": 0.1, "headline_snippet": "Some headline text"}}
        )
        result = store.get_finbert_score(h)
        assert result == pytest.approx({"positive": 0.7, "neutral": 0.2, "negative": 0.1})

    def test_cache_miss_returns_none(self, tmp_path):
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "finbert3.db"))
        assert store.get_finbert_score(_content_hash("never scored")) is None

    def test_upsert_overwrites_same_hash(self, tmp_path):
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "finbert4.db"))
        h = _content_hash("Company beats expectations")
        store.save_finbert_scores({h: {"positive": 0.1, "neutral": 0.8, "negative": 0.1}})
        store.save_finbert_scores({h: {"positive": 0.9, "neutral": 0.05, "negative": 0.05}})
        result = store.get_finbert_score(h)
        assert result == pytest.approx({"positive": 0.9, "neutral": 0.05, "negative": 0.05})

    def test_empty_scores_is_a_noop(self, tmp_path):
        import sqlite3
        from contextlib import closing
        from data.historical_store import HistoricalStore

        db = str(tmp_path / "finbert5.db")
        store = HistoricalStore(db_path=db)
        store.save_finbert_scores({})  # must not raise
        with closing(sqlite3.connect(db)) as conn, conn:
            count = conn.execute("SELECT COUNT(*) FROM finbert_score_cache").fetchone()[0]
        assert count == 0

    def test_write_failure_is_swallowed(self, tmp_path, monkeypatch):
        """CONSTRAINT #6: a write failure must never raise out of this method."""
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "finbert6.db"))

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated DB failure")

        monkeypatch.setattr(store, "_now_utc_iso", _boom)
        store.save_finbert_scores({"deadbeef": {"positive": 0.5, "neutral": 0.3, "negative": 0.2}})  # must not raise

    def test_read_failure_returns_none(self, tmp_path, monkeypatch):
        """CONSTRAINT #6: a read failure must never raise; degrades to None."""
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "finbert7.db"))
        # Break the session factory (session_scope(self.Session) calls
        # self.Session(), which raises TypeError against None) to simulate
        # a genuine read failure without touching sqlite internals directly.
        monkeypatch.setattr(store, "Session", None)
        assert store.get_finbert_score("deadbeef") is None

    def test_row_with_null_column_treated_as_cache_miss_not_fabricated(self, tmp_path):
        """Honesty-audit regression: a row with any NULL positive/neutral/
        negative column (partial write, manual DB edit, future write-path
        regression -- the DDL declares these nullable) must be treated
        identically to a cache miss (CONSTRAINT #4: never substitute a
        fabricated 0.0 for a missing component), so the caller re-scores
        the headline fresh instead of trusting a malformed cached value."""
        import sqlite3
        from contextlib import closing
        from data.historical_store import HistoricalStore

        db = str(tmp_path / "finbert8.db")
        store = HistoricalStore(db_path=db)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                "INSERT INTO finbert_score_cache "
                "(content_hash, positive, neutral, negative, scored_at) "
                "VALUES (?, ?, NULL, ?, ?)",
                ("deadbeef", 0.5, 0.1, "2026-07-23T00:00:00Z"),
            )
            conn.commit()
        assert store.get_finbert_score("deadbeef") is None

    def test_count_finbert_scores_empty_table_is_zero(self, tmp_path):
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "finbert9.db"))
        assert store.count_finbert_scores() == 0

    def test_count_finbert_scores_counts_all_rows(self, tmp_path):
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "finbert10.db"))
        store.save_finbert_scores({
            _content_hash("headline one"): {"positive": 0.5, "neutral": 0.3, "negative": 0.2},
            _content_hash("headline two"): {"positive": 0.1, "neutral": 0.8, "negative": 0.1},
        })
        assert store.count_finbert_scores() == 2

    def test_count_finbert_scores_since_filters_by_scored_at(self, tmp_path):
        import sqlite3
        from contextlib import closing
        from data.historical_store import HistoricalStore

        db = str(tmp_path / "finbert11.db")
        store = HistoricalStore(db_path=db)
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute(
                "INSERT INTO finbert_score_cache "
                "(content_hash, positive, neutral, negative, scored_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("old-hash", 0.5, 0.3, 0.2, "2020-01-01T00:00:00+00:00"),
            )
            conn.execute(
                "INSERT INTO finbert_score_cache "
                "(content_hash, positive, neutral, negative, scored_at) "
                "VALUES (?, ?, ?, ?, ?)",
                ("new-hash", 0.1, 0.8, 0.1, "2026-08-01T00:00:00+00:00"),
            )
            conn.commit()
        cutoff = datetime(2026, 1, 1, tzinfo=timezone.utc)
        assert store.count_finbert_scores(since=cutoff) == 1
        assert store.count_finbert_scores() == 2

    def test_count_finbert_scores_read_failure_returns_zero(self, tmp_path, monkeypatch):
        """CONSTRAINT #6: a read failure must never raise; degrades to 0."""
        from data.historical_store import HistoricalStore

        store = HistoricalStore(db_path=str(tmp_path / "finbert12.db"))
        monkeypatch.setattr(store, "Session", None)
        assert store.count_finbert_scores() == 0


# ===========================================================================
# TestSignalCompute
# ===========================================================================

class TestSignalCompute:
    def _make_row(self, symbol: str) -> pd.Series:
        return pd.Series({"Symbol": symbol, "Ticker": symbol})

    def test_compute_reads_cached_score(self):
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.75}
        # A real-headline day: _news_archive_scores holds the same value
        # _score_via_provider would have archived (see confidence honesty
        # tests below for the zero-headline-day counterpart).
        sig._news_archive_scores = {"AAPL": 0.75}
        sig._earnings_dt = {"AAPL": None}
        out = sig.compute(self._make_row("AAPL"), _make_context())
        assert abs(out.score - 0.75) < 1e-6
        assert out.confidence == 0.75

    def test_compute_absent_symbol_returns_zero(self):
        sig = _make_signal()
        out = sig.compute(self._make_row("TSLA"), _make_context())
        assert out.score == 0.0
        assert out.confidence == 0.5

    def test_compute_confidence_reflects_genuine_headlines_not_mere_presence(self):
        """CONSTRAINT #4 honesty fix: confidence must distinguish a real
        scored-headline day from a zero-headline/fetch-error day that merely
        fell back to the deliberate 0.0 neutral -- `symbol in self._news_scores`
        alone can't tell those apart, since _news_scores is always populated
        once a provider is configured. _news_archive_scores is the honest
        signal (NaN exactly on a zero-headline/fetch-error day)."""
        sig = _make_signal()
        # Mirrors _score_via_provider's own zero-headline fallback: live
        # score stays a safe finite neutral, archive score stays NaN.
        sig._news_scores = {"AAPL": 0.0}
        sig._news_archive_scores = {"AAPL": float("nan")}
        sig._earnings_dt = {"AAPL": None}
        out = sig.compute(self._make_row("AAPL"), _make_context())
        assert out.confidence == 0.5

    def test_compute_confidence_high_on_genuine_headline_day(self):
        """Counterpart to the zero-headline case above: a real archived
        score (non-NaN) reports the higher confidence."""
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.42}
        sig._news_archive_scores = {"AAPL": 0.42}
        sig._earnings_dt = {"AAPL": None}
        out = sig.compute(self._make_row("AAPL"), _make_context())
        assert out.confidence == 0.75

    def test_compute_social_score_nan_degrades_to_headline_only(self):
        """Defensive NaN guard: an unguarded read of
        credibility_weighted_sentiment could propagate NaN into
        SignalOutput.score, corrupting final_score for every other signal
        module this cycle via the aggregator's unguarded score*weight
        multiply. A NaN social score must degrade to the headline-only
        score, mirroring _build_archive_scores' existing guard on the same
        field."""
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.4}
        sig._news_archive_scores = {"AAPL": 0.4}
        sig._earnings_dt = {"AAPL": None}
        sig._sentiment_credibility = {
            "AAPL": {"credibility_weighted_sentiment": float("nan")}
        }
        out = sig.compute(self._make_row("AAPL"), _make_context())
        assert not math.isnan(out.score)
        assert abs(out.score - 0.4) < 1e-6
        assert "social blend" not in out.explanation

    def test_compute_social_score_finite_still_blends(self):
        """No-regression sanity check: a genuine finite social score still
        blends exactly as before the NaN guard was added."""
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.4}
        sig._news_archive_scores = {"AAPL": 0.4}
        sig._earnings_dt = {"AAPL": None}
        sig._sentiment_credibility = {
            "AAPL": {"credibility_weighted_sentiment": 0.8}
        }
        with patch("settings.settings.SENTIMENT_SOCIAL_BLEND_WEIGHT", 0.4):
            out = sig.compute(self._make_row("AAPL"), _make_context())
        expected = 0.6 * 0.4 + 0.4 * 0.8
        assert abs(out.score - expected) < 1e-6
        assert "social blend" in out.explanation

    def test_compute_negative_score(self):
        sig = _make_signal()
        sig._news_scores = {"MSFT": -0.5}
        sig._earnings_dt = {}
        out = sig.compute(self._make_row("MSFT"), _make_context())
        assert out.score < 0

    def test_compute_explanation_contains_direction(self):
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.6}
        sig._earnings_dt = {}
        out = sig.compute(self._make_row("aapl"), _make_context())  # lowercase
        assert "positive" in out.explanation.lower()

    def test_compute_explanation_includes_earnings_date(self):
        sig = _make_signal()
        now = datetime.now(timezone.utc)
        sig._news_scores = {"NVDA": 0.3}
        sig._earnings_dt = {"NVDA": now + timedelta(days=5)}
        out = sig.compute(self._make_row("NVDA"), _make_context())
        assert "earnings" in out.explanation.lower()

    def test_compute_output_score_in_bounds(self):
        sig = _make_signal()
        for score in [0.9, -0.9, 0.0, 1.0, -1.0]:
            sig._news_scores = {"X": score}
            sig._earnings_dt = {}
            out = sig.compute(self._make_row("X"), _make_context())
            assert -1.0 <= out.score <= 1.0


# ===========================================================================
# TestPreCompute
# ===========================================================================

class TestPreCompute:
    def test_no_api_key_gives_zero_scores(self):
        """pre_compute returns 0.0 for all symbols when FMP_API_KEY is absent."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL", "MSFT"])
        with patch("settings.settings.FMP_API_KEY", ""):
            sig.pre_compute(universe, ctx)
        # When no key, caches should be empty (module logs info and returns)
        assert sig._news_scores == {}

    def test_provider_error_per_symbol_resilient(self):
        """per-symbol provider errors do not abort the batch."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL", "MSFT", "GOOG"])
        mock_client = MagicMock()
        mock_client.company_news.side_effect = RuntimeError("rate limit")
        mock_client.earnings_dates.return_value = []
        with patch("settings.settings.FMP_API_KEY", "test_key"):
            with _patched_news_provider(mock_client):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    sig.pre_compute(universe, ctx)
        # All symbols should have 0.0 scores (error path)
        for sym in ["AAPL", "MSFT", "GOOG"]:
            assert sig._news_scores.get(sym, 0.0) == 0.0

    def test_pre_compute_populates_context_fields(self):
        """pre_compute writes news_sentiment_scores and earnings_dates into context."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        mock_client = MagicMock()
        mock_client.company_news.return_value = [
            {"headline": "Apple beats earnings expectations"}
        ]
        mock_client.earnings_dates.return_value = []
        with patch("settings.settings.FMP_API_KEY", "test_key"):
            with _patched_news_provider(mock_client):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    with patch("signals.news_catalyst.time.sleep"):  # skip courtesy delay
                        sig.pre_compute(universe, ctx)
        assert isinstance(ctx.news_sentiment_scores, dict)
        assert isinstance(ctx.earnings_dates, dict)
        assert "AAPL" in ctx.news_sentiment_scores

    def test_pre_compute_empty_news_gives_zero(self):
        """Empty news list → sentiment score 0.0 (no crash)."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        mock_client = MagicMock()
        mock_client.company_news.return_value = []
        mock_client.earnings_dates.return_value = []
        with patch("settings.settings.FMP_API_KEY", "test_key"):
            with _patched_news_provider(mock_client):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    with patch("signals.news_catalyst.time.sleep"):
                        sig.pre_compute(universe, ctx)
        assert sig._news_scores.get("AAPL", -999) == 0.0

    def test_pre_compute_earnings_suppresses_score(self):
        """News score is zeroed when earnings are within 48h."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        now = datetime.now(timezone.utc)
        soon = (now + timedelta(hours=24)).strftime("%Y-%m-%d")

        mock_client = MagicMock()
        mock_client.company_news.return_value = [
            {"headline": "Apple beats and surges"}
        ]
        mock_client.earnings_dates.return_value = [soon]
        with patch("settings.settings.FMP_API_KEY", "test_key"):
            with _patched_news_provider(mock_client):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    with patch("signals.news_catalyst.time.sleep"):
                        sig.pre_compute(universe, ctx)
        # Earnings within 48h → score should be 0.0 (suppressed)
        assert sig._news_scores.get("AAPL", -999) == 0.0

    def test_pre_compute_empty_universe(self):
        """Empty universe DataFrame → no crash, empty caches."""
        sig = _make_signal()
        ctx = _make_context()
        universe = pd.DataFrame({"Symbol": []})
        mock_client = MagicMock()
        with patch("settings.settings.FMP_API_KEY", "test_key"):
            with _patched_news_provider(mock_client):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    sig.pre_compute(universe, ctx)
        assert sig._news_scores == {}


# ===========================================================================
# TestNewsHistoryArchive -- forward-archive write hook (no backtest reads this yet)
# ===========================================================================

class TestNewsHistoryArchive:
    def test_pre_compute_archives_scores_when_enabled(self):
        """pre_compute() writes the cycle's scores via HistoricalStore.save_news_sentiment
        when settings.NEWS_HISTORY_CAPTURE_ENABLED is True (the default)."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        mock_client = MagicMock()
        mock_client.company_news.return_value = [{"headline": "Apple beats"}]
        mock_client.earnings_dates.return_value = []

        mock_store_instance = MagicMock()
        # A bare, unconfigured MagicMock().get_finbert_score(...) call would
        # return a truthy, non-None MagicMock -- score_headlines() would
        # read that as a real cache HIT for every headline (instead of the
        # intended miss) and skip lexicon scoring entirely. Explicitly
        # returning None here keeps this test exercising the real lexicon
        # scoring path, matching its pre-batching intent.
        mock_store_instance.get_finbert_score.return_value = None
        # No real credibility-aggregate rows for this cycle -- an
        # unconfigured MagicMock here would otherwise be read by
        # _build_archive_scores as truthy "real social data" (MagicMock's
        # default __float__ makes math.isnan() on it False), contaminating
        # the archived score with a Mock object instead of the pure
        # headline value this test is about.
        mock_store_instance.get_sentiment_aggregate_by_symbol.return_value = {}
        mock_store_cls = MagicMock(return_value=mock_store_instance)

        with patch("settings.settings.FMP_API_KEY", "test_key"):
            with _patched_news_provider(mock_client):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    with patch("signals.news_catalyst.time.sleep"):
                        with patch("data.historical_store.HistoricalStore", mock_store_cls):
                            sig.pre_compute(universe, ctx)

        # pre_compute() now also constructs HistoricalStore for the Phase 4
        # credibility-aggregate read AND score_headlines()'s content-hash
        # cache check/write, in addition to this archive write -- assert
        # the write itself, not the raw constructor call count.
        mock_store_instance.save_news_sentiment.assert_called_once()
        call_args = mock_store_instance.save_news_sentiment.call_args
        # Archived score is _build_archive_scores()'s output, which with no
        # social data reduces to exactly _news_archive_scores' values (see
        # TestArchiveVsLiveScoreHonesty for the case where they diverge) --
        # a NEW dict object, not the same one _news_scores holds either.
        assert call_args[0][0] == sig._news_archive_scores
        assert call_args[0][0] is not sig._news_scores
        assert call_args[0][0] is not sig._news_archive_scores

    def test_archive_disabled_skips_write(self):
        """settings.NEWS_HISTORY_CAPTURE_ENABLED=False must skip the write entirely."""
        mock_store_cls = MagicMock()
        with patch("settings.settings.NEWS_HISTORY_CAPTURE_ENABLED", False):
            with patch("data.historical_store.HistoricalStore", mock_store_cls):
                NewsCatalystSignal._archive_news_history({"AAPL": 0.5})
        mock_store_cls.assert_not_called()

    def test_archive_failure_never_propagates(self):
        """CONSTRAINT #6: a HistoricalStore failure inside the archive hook must
        never raise out of pre_compute (or the standalone helper)."""
        mock_store_cls = MagicMock(side_effect=RuntimeError("db unavailable"))
        with patch("data.historical_store.HistoricalStore", mock_store_cls):
            NewsCatalystSignal._archive_news_history({"AAPL": 0.5})  # must not raise

    def test_empty_scores_does_not_construct_store(self):
        mock_store_cls = MagicMock()
        with patch("data.historical_store.HistoricalStore", mock_store_cls):
            NewsCatalystSignal._archive_news_history({})
        mock_store_cls.assert_not_called()


# ===========================================================================
# TestArchiveVsLiveScoreHonesty -- the fabricated-0.0 fix
#
# Previously, both a fetch/scoring FAILURE (an exception during the news provider or
# FinBERT calls) and a genuinely EMPTY headline list persisted as a literal
# 0.0 in news_history, indistinguishable from a real, computed neutral
# score. HistoricalStore.save_news_sentiment already NaN-shapes a NaN to a
# NULL row (never a fabricated 0.0) -- the bug was that pre_compute() never
# actually produced a NaN in either case. It now does, via a SEPARATE
# _news_archive_scores dict; _news_scores (fed to compute() -> the live
# trading signal via SignalAggregator.aggregate()) is deliberately left
# untouched, because aggregate()'s weighted-sum loop (`contrib = output.score
# * weight`) has no NaN/None guard: a NaN score there would corrupt
# final_score for every OTHER module that cycle (NaN propagates through
# addition), and a None score would crash the multiply outright. This class
# proves the live score never carries the fix and the archive score always
# does.
# ===========================================================================

class TestArchiveVsLiveScoreHonesty:
    def test_exception_path_archives_nan_but_live_score_stays_zero(self):
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        mock_client = MagicMock()
        mock_client.company_news.side_effect = RuntimeError("rate limit")
        mock_client.earnings_dates.return_value = []
        with patch("settings.settings.FMP_API_KEY", "test_key"):
            with _patched_news_provider(mock_client):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    sig.pre_compute(universe, ctx)

        # Live score: unaffected, still the safe finite sentinel.
        assert sig._news_scores["AAPL"] == 0.0
        # Archive score: honestly NaN, distinguishable from real neutral.
        assert math.isnan(sig._news_archive_scores["AAPL"])

    def test_empty_headlines_archives_nan_but_live_score_stays_zero(self):
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        mock_client = MagicMock()
        mock_client.company_news.return_value = []  # zero headlines this cycle
        mock_client.earnings_dates.return_value = []
        with patch("settings.settings.FMP_API_KEY", "test_key"):
            with _patched_news_provider(mock_client):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    with patch("signals.news_catalyst.time.sleep"):
                        sig.pre_compute(universe, ctx)

        assert sig._news_scores["AAPL"] == 0.0
        assert math.isnan(sig._news_archive_scores["AAPL"])

    def test_successful_scoring_archives_the_same_real_value_as_live(self):
        """When there genuinely IS a headline to score, both dicts hold the
        SAME real (non-NaN) value -- the split only diverges on absence of
        data, never on a real result."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        mock_client = MagicMock()
        mock_client.company_news.return_value = [{"headline": "Apple beats and surges"}]
        mock_client.earnings_dates.return_value = []
        with patch("settings.settings.FMP_API_KEY", "test_key"):
            with _patched_news_provider(mock_client):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    with patch("signals.news_catalyst.time.sleep"):
                        sig.pre_compute(universe, ctx)

        assert not math.isnan(sig._news_scores["AAPL"])
        assert sig._news_archive_scores["AAPL"] == pytest.approx(sig._news_scores["AAPL"])

    def test_mixed_batch_only_the_failed_symbol_archives_nan(self):
        """One symbol fails, one succeeds, in the SAME pre_compute() call --
        proves the per-symbol distinction isn't accidentally batch-wide."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["BAD", "GOOD"])
        mock_client = MagicMock()

        def _company_news(symbol, lookback):
            if symbol == "BAD":
                raise RuntimeError("simulated failure")
            return [{"headline": "Great quarter"}]

        mock_client.company_news.side_effect = _company_news
        mock_client.earnings_dates.return_value = []
        with patch("settings.settings.FMP_API_KEY", "test_key"):
            with _patched_news_provider(mock_client):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    with patch("signals.news_catalyst.time.sleep"):
                        sig.pre_compute(universe, ctx)

        assert math.isnan(sig._news_archive_scores["BAD"])
        assert not math.isnan(sig._news_archive_scores["GOOD"])
        # Live scores are both safe finite floats regardless.
        assert sig._news_scores["BAD"] == 0.0
        assert not math.isnan(sig._news_scores["GOOD"])

    def test_archived_nan_persists_as_null_not_a_fabricated_zero(self):
        """End-to-end proof that the honest NaN this module now produces is
        exactly what HistoricalStore.save_news_sentiment already NaN-shapes
        to a NULL row -- the fix closes the gap between a producer that
        never emitted NaN and a persistence layer that was always ready for
        one."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        mock_client = MagicMock()
        mock_client.company_news.side_effect = RuntimeError("rate limit")
        mock_client.earnings_dates.return_value = []

        mock_store_instance = MagicMock()
        mock_store_instance.get_finbert_score.return_value = None
        # See the identical comment in test_pre_compute_archives_scores_when_enabled:
        # an unconfigured MagicMock return here would read as real social
        # data and mask the NaN this test is verifying.
        mock_store_instance.get_sentiment_aggregate_by_symbol.return_value = {}
        mock_store_cls = MagicMock(return_value=mock_store_instance)

        with patch("settings.settings.FMP_API_KEY", "test_key"):
            with _patched_news_provider(mock_client):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    with patch("data.historical_store.HistoricalStore", mock_store_cls):
                        sig.pre_compute(universe, ctx)

        archived = mock_store_instance.save_news_sentiment.call_args[0][0]
        assert math.isnan(archived["AAPL"])


# ===========================================================================
# TestArchiveScoresIncludeSocialBlend -- the free-source archival fix
#
# Before this fix, news_history (what the webapp's Sentiment Dynamics screen
# charts) was archived ONLY from headline scores, and the archive
# call never even ran without a configured FMP_API_KEY -- even though
# the free multi-source pipeline (GDELT/EDGAR/Reddit/Google News, via
# _run_multi_source_ingestion/_read_sentiment_credibility_aggregate) runs
# every cycle independent of the headline provider and already feeds compute()'s live
# trading score. _build_archive_scores() closes that gap: it archives the
# SAME headline+social blend compute() uses, and pre_compute() now calls the
# archive step unconditionally, not only inside the provider branch.
# ===========================================================================

class TestArchiveScoresIncludeSocialBlend:
    def test_headline_only_returns_headline_value(self):
        sig = _make_signal()
        sig._news_archive_scores = {"AAPL": 0.6}
        sig._sentiment_credibility = {}
        out = sig._build_archive_scores(["AAPL"])
        assert out == {"AAPL": 0.6}

    def test_social_only_returns_social_value(self):
        """No headline score at all for this symbol (e.g. no
        FMP_API_KEY configured) but real free-source social data exists
        -- must archive the social value, not NaN."""
        sig = _make_signal()
        sig._news_archive_scores = {}
        sig._sentiment_credibility = {
            "AAPL": {"credibility_weighted_sentiment": 0.7, "bot_activity_ratio": 0.0,
                     "aggregated_source_credibility": 1.0},
        }
        out = sig._build_archive_scores(["AAPL"])
        assert out == {"AAPL": 0.7}

    def test_both_present_blends_with_configured_weight(self):
        sig = _make_signal()
        sig._news_archive_scores = {"AAPL": 0.8}
        sig._sentiment_credibility = {
            "AAPL": {"credibility_weighted_sentiment": 0.0, "bot_activity_ratio": 0.0,
                     "aggregated_source_credibility": 1.0},
        }
        with patch("settings.settings.SENTIMENT_SOCIAL_BLEND_WEIGHT", 0.4):
            out = sig._build_archive_scores(["AAPL"])
        # 0.6 * 0.8 (headline) + 0.4 * 0.0 (social) = 0.48 -- same formula as
        # compute()'s live blend (TestSentimentCredibilityBlend uses the
        # identical inputs/weight for the live-score version of this math).
        assert abs(out["AAPL"] - 0.48) < 1e-6

    def test_neither_present_is_honest_nan(self):
        sig = _make_signal()
        sig._news_archive_scores = {}
        sig._sentiment_credibility = {}
        out = sig._build_archive_scores(["AAPL"])
        assert math.isnan(out["AAPL"])

    def test_headline_nan_but_social_real_uses_social(self):
        """A news-provider fetch/scoring failure for this symbol (NaN in
        _news_archive_scores) must not suppress a genuinely real social
        score for the same symbol."""
        sig = _make_signal()
        sig._news_archive_scores = {"AAPL": float("nan")}
        sig._sentiment_credibility = {
            "AAPL": {"credibility_weighted_sentiment": -0.3, "bot_activity_ratio": 0.0,
                     "aggregated_source_credibility": 1.0},
        }
        out = sig._build_archive_scores(["AAPL"])
        assert out["AAPL"] == pytest.approx(-0.3)

    def test_missing_symbol_from_both_dicts_is_nan(self):
        sig = _make_signal()
        sig._news_archive_scores = {}
        sig._sentiment_credibility = {}
        out = sig._build_archive_scores(["MSFT"])
        assert math.isnan(out["MSFT"])

    def test_pre_compute_archives_without_provider_key_when_social_data_exists(self):
        """The actual bug this fix closes: with no FMP_API_KEY, the
        archive call must still fire and must carry the real free-source
        social score -- not stay permanently unreached."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        mock_store_instance = MagicMock()
        mock_store_instance.get_sentiment_aggregate_by_symbol.return_value = {
            "AAPL": {"credibility_weighted_sentiment": 0.55, "bot_activity_ratio": 0.0,
                     "aggregated_source_credibility": 1.0},
        }
        mock_store_cls = MagicMock(return_value=mock_store_instance)
        with patch("settings.settings.FMP_API_KEY", ""):
            with patch("data.historical_store.HistoricalStore", mock_store_cls):
                sig.pre_compute(universe, ctx)

        mock_store_instance.save_news_sentiment.assert_called_once()
        archived = mock_store_instance.save_news_sentiment.call_args[0][0]
        assert archived["AAPL"] == pytest.approx(0.55)

    def test_pre_compute_archives_nan_without_provider_key_or_social_data(self):
        """No provider, no social data -- archive still fires (proving it's
        no longer gated on the provider at all) but honestly records NaN."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        mock_store_instance = MagicMock()
        mock_store_instance.get_sentiment_aggregate_by_symbol.return_value = {}
        mock_store_cls = MagicMock(return_value=mock_store_instance)
        with patch("settings.settings.FMP_API_KEY", ""):
            with patch("data.historical_store.HistoricalStore", mock_store_cls):
                sig.pre_compute(universe, ctx)

        mock_store_instance.save_news_sentiment.assert_called_once()
        archived = mock_store_instance.save_news_sentiment.call_args[0][0]
        assert math.isnan(archived["AAPL"])


# ===========================================================================
# TestRegistration
# ===========================================================================

class TestRegistration:
    def test_news_catalyst_in_registry(self):
        from signals.registry import global_registry
        import signals.news_catalyst  # noqa: F401 — ensure import side-effect ran
        assert "news_catalyst" in global_registry.get_all()

    def test_registered_instance_is_NewsCatalystSignal(self):
        from signals.registry import global_registry
        mod = global_registry.get_all().get("news_catalyst")
        assert isinstance(mod, NewsCatalystSignal)

    def test_signal_weight_configured(self):
        from settings import settings
        assert "news_catalyst" in settings.SIGNAL_WEIGHTS
        assert settings.SIGNAL_WEIGHTS["news_catalyst"] >= 0.0


# ===========================================================================
# TestFmpOnlyDispatchers -- FMP-only company-news / earnings dispatchers
#
# fetch_company_headlines()/fetch_next_earnings_any() read FMP only, gated on
# settings.FMP_NEWS_ENABLED + settings.FMP_API_KEY. (Finnhub was the unreached
# fallback and was removed 2026-09.) When FMP is off, unconfigured, fails or
# returns nothing, both return the same honest empty result ([] / None) and
# never raise.
# ===========================================================================

class TestFmpOnlyDispatchers:
    # -----------------------------------------------------------------
    # fetch_company_headlines
    # -----------------------------------------------------------------

    def test_headlines_fmp_disabled_returns_empty_without_network(self):
        with patch("settings.settings.FMP_NEWS_ENABLED", False):
            with patch("data.fmp_client.stock_news") as mock_stock_news:
                result = fetch_company_headlines("AAPL", 7)
        mock_stock_news.assert_not_called()
        assert result == []

    def test_headlines_fmp_enabled_returns_normalized_items(self):
        # Published inside the 7-day window: the FMP news store (FMP PR 3)
        # serves only [window start, now], as FMP's own from/to window would.
        from data.fmp_client import NEWS_TZ

        recent = (datetime.now(timezone.utc) - timedelta(days=1)).astimezone(NEWS_TZ)
        fmp_articles = [
            {
                "title": "FMP: Apple beats and raises guidance",
                "publishedDate": recent.strftime("%Y-%m-%d %H:%M:%S"),
                "url": "https://example.com/aapl-1",
                "site": "example.com",
                "text": "Apple posted strong quarterly results.",
            },
        ]
        with patch("settings.settings.FMP_NEWS_ENABLED", True):
            with patch("settings.settings.FMP_API_KEY", "test-fmp-key"):
                with patch("data.fmp_client.stock_news", return_value=fmp_articles):
                    result = fetch_company_headlines("AAPL", 7)
        assert len(result) == 1
        assert result[0]["headline"] == "FMP: Apple beats and raises guidance"
        assert result[0]["source"] == "example.com"
        assert result[0]["_provider"] == "fmp"

    def test_headlines_fmp_returns_empty_gives_empty(self):
        with patch("settings.settings.FMP_NEWS_ENABLED", True):
            with patch("settings.settings.FMP_API_KEY", "test-fmp-key"):
                with patch("data.fmp_client.stock_news", return_value=[]):
                    result = fetch_company_headlines("AAPL", 7)
        assert result == []

    def test_headlines_fmp_unavailable_gives_empty_never_raises(self):
        from data.fmp_client import FMPUnavailable

        with patch("settings.settings.FMP_NEWS_ENABLED", True):
            with patch("settings.settings.FMP_API_KEY", "test-fmp-key"):
                with patch(
                    "data.fmp_client.stock_news",
                    side_effect=FMPUnavailable("simulated FMP outage"),
                ):
                    result = fetch_company_headlines("AAPL", 7)
        assert result == []

    def test_fmp_helper_returns_empty_when_key_missing_even_if_enabled(self):
        """_fetch_company_headlines_fmp itself is gated on BOTH
        FMP_NEWS_ENABLED and FMP_API_KEY -- enabled with no key is still a
        no-op, zero network calls."""
        with patch("settings.settings.FMP_NEWS_ENABLED", True):
            with patch("settings.settings.FMP_API_KEY", None):
                with patch("data.fmp_client.stock_news") as mock_stock_news:
                    result = _fetch_company_headlines_fmp("AAPL", 7)
        mock_stock_news.assert_not_called()
        assert result == []

    # -----------------------------------------------------------------
    # fetch_next_earnings_any
    # -----------------------------------------------------------------

    def test_earnings_fmp_disabled_returns_none_without_network(self):
        with patch("settings.settings.FMP_NEWS_ENABLED", False):
            with patch("data.fmp_feeds_company.fetch_earnings_rows") as mock_rows:
                result = fetch_next_earnings_any("AAPL")
        mock_rows.assert_not_called()
        assert result is None

    def test_earnings_fmp_enabled_picks_soonest_future_date(self):
        now = datetime.now(timezone.utc)
        soon = (now + timedelta(days=5)).strftime("%Y-%m-%d")
        later = (now + timedelta(days=40)).strftime("%Y-%m-%d")
        rows = [
            {"symbol": "AAPL", "event_date": later, "source": "fmp"},
            {"symbol": "AAPL", "event_date": soon, "source": "fmp"},
        ]
        with patch("settings.settings.FMP_NEWS_ENABLED", True):
            with patch("settings.settings.FMP_API_KEY", "test-fmp-key"):
                with patch("data.fmp_feeds_company.fetch_earnings_rows", return_value=rows):
                    result = fetch_next_earnings_any("AAPL")
        assert result is not None
        assert result.strftime("%Y-%m-%d") == soon

    def test_earnings_fmp_returns_empty_gives_none(self):
        with patch("settings.settings.FMP_NEWS_ENABLED", True):
            with patch("settings.settings.FMP_API_KEY", "test-fmp-key"):
                with patch("data.fmp_feeds_company.fetch_earnings_rows", return_value=[]):
                    result = fetch_next_earnings_any("AAPL")
        assert result is None

    def test_earnings_fmp_only_past_rows_gives_none(self):
        """fetch_earnings_rows() can legitimately return only historical
        rows (no future-dated event scheduled yet) -- the future-date filter
        then yields nothing, which is an honest None."""
        past = (datetime.now(timezone.utc) - timedelta(days=90)).strftime("%Y-%m-%d")
        rows = [{"symbol": "AAPL", "event_date": past, "source": "fmp"}]
        with patch("settings.settings.FMP_NEWS_ENABLED", True):
            with patch("settings.settings.FMP_API_KEY", "test-fmp-key"):
                with patch("data.fmp_feeds_company.fetch_earnings_rows", return_value=rows):
                    result = fetch_next_earnings_any("AAPL")
        assert result is None

    def test_earnings_fmp_failure_gives_none_never_raises(self):
        with patch("settings.settings.FMP_NEWS_ENABLED", True):
            with patch("settings.settings.FMP_API_KEY", "test-fmp-key"):
                with patch(
                    "data.fmp_feeds_company.fetch_earnings_rows",
                    side_effect=RuntimeError("boom"),
                ):
                    result = fetch_next_earnings_any("AAPL")
        assert result is None

    # -----------------------------------------------------------------
    # NewsCatalystSignal.pre_compute() -- FMP-only gate acceptance
    # -----------------------------------------------------------------

    def test_pre_compute_accepts_fmp_only_configuration(self):
        """With FMP as the sole configured provider, pre_compute must NOT
        take the 'no provider configured' early-return branch: _news_scores
        gets populated, not left {}."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        fmp_articles = [
            {
                "title": "Apple beats and raises full-year guidance",
                "publishedDate": "2026-08-01 09:30:00",
                "url": "https://example.com/aapl-2",
                "site": "example.com",
                "text": "Apple posted strong quarterly results.",
            },
        ]
        with patch("settings.settings.FMP_NEWS_ENABLED", True):
            with patch("settings.settings.FMP_API_KEY", "test-fmp-key"):
                with patch("data.fmp_client.stock_news", return_value=fmp_articles):
                    with patch("data.fmp_feeds_company.fetch_earnings_rows", return_value=[]):
                        with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                            with patch("signals.news_catalyst.time.sleep"):
                                sig.pre_compute(universe, ctx)
        assert sig._news_scores != {}
        assert "AAPL" in sig._news_scores
        assert ctx.news_sentiment_scores != {}

    def test_removed_finnhub_surface_is_gone(self):
        """Finnhub was removed 2026-09: no client builder, no Finnhub-only
        fetchers, no old private alias."""
        import signals.news_catalyst as nc

        for name in ("build_finnhub_client", "fetch_company_news", "fetch_next_earnings"):
            assert not hasattr(nc, name), name
        assert not hasattr(NewsCatalystSignal, "_score_via_finnhub")


# ===========================================================================
# TestSettings
# ===========================================================================

class TestMultiSourceIngestion:
    """_run_multi_source_ingestion() -- the only call site that invokes
    CompositeSentimentSource in the live pipeline. Without it,
    sentiment_ingestion_audit never accumulates rows regardless of how much
    time passes -- these tests pin down that it actually runs when enabled,
    and stays a true no-op (no network attempted) by default."""

    def test_disabled_by_default_is_a_noop(self):
        """SENTIMENT_INGESTION_ENABLED defaults False -- no source is ever
        constructed or called. This is the fast-path every other test file
        in this repo relies on (e.g. main.py/main_orchestrator.py tests that
        build a real universe and call pre_compute transitively)."""
        sig = _make_signal()
        with patch("data.sentiment_sources.get_sentiment_source") as mock_getter:
            sig._run_multi_source_ingestion(["AAPL"])
        mock_getter.assert_not_called()

    def test_calls_fetch_and_archive_for_every_symbol(self):
        sig = _make_signal()
        mock_source = MagicMock()
        with patch("settings.settings.SENTIMENT_INGESTION_ENABLED", True):
            with patch("data.sentiment_sources.get_sentiment_source", return_value=mock_source):
                sig._run_multi_source_ingestion(["AAPL", "MSFT", "GOOG"])
        assert mock_source.fetch_and_archive.call_count == 3
        called_symbols = {c.args[0] for c in mock_source.fetch_and_archive.call_args_list}
        assert called_symbols == {"AAPL", "MSFT", "GOOG"}

    def test_symbols_are_ingested_in_parallel(self):
        """Review 2026-11-23: the serial loop took ~34 s for 36 symbols. Four
        slow symbols now overlap instead of running back to back."""
        import threading
        import time as _time

        sig = _make_signal()
        active, peak, lock = [0], [0], threading.Lock()

        def _slow(symbol):
            with lock:
                active[0] += 1
                peak[0] = max(peak[0], active[0])
            _time.sleep(0.1)
            with lock:
                active[0] -= 1

        mock_source = MagicMock()
        mock_source.fetch_and_archive.side_effect = _slow
        with patch("settings.settings.SENTIMENT_INGESTION_ENABLED", True):
            with patch("data.sentiment_sources.get_sentiment_source", return_value=mock_source):
                sig._run_multi_source_ingestion(["AAPL", "MSFT", "GOOG", "AMZN"])
        assert mock_source.fetch_and_archive.call_count == 4
        assert peak[0] > 1

    def test_calls_reset_cycle_once(self):
        sig = _make_signal()
        mock_source = MagicMock()
        with patch("settings.settings.SENTIMENT_INGESTION_ENABLED", True):
            with patch("data.sentiment_sources.get_sentiment_source", return_value=mock_source):
                sig._run_multi_source_ingestion(["AAPL"])
        mock_source.reset_cycle.assert_called_once()

    def test_respects_sentiment_audit_enabled_gate(self):
        sig = _make_signal()
        mock_source = MagicMock()
        with patch("settings.settings.SENTIMENT_INGESTION_ENABLED", True):
            with patch("settings.settings.SENTIMENT_AUDIT_ENABLED", False):
                with patch("data.sentiment_sources.get_sentiment_source", return_value=mock_source):
                    sig._run_multi_source_ingestion(["AAPL"])
        mock_source.fetch_and_archive.assert_not_called()

    def test_per_symbol_failure_does_not_block_others(self):
        sig = _make_signal()
        mock_source = MagicMock()
        mock_source.fetch_and_archive.side_effect = [RuntimeError("boom"), None, None]
        with patch("settings.settings.SENTIMENT_INGESTION_ENABLED", True):
            with patch("data.sentiment_sources.get_sentiment_source", return_value=mock_source):
                sig._run_multi_source_ingestion(["AAPL", "MSFT", "GOOG"])  # must not raise
        assert mock_source.fetch_and_archive.call_count == 3

    def test_setup_failure_never_raises(self):
        sig = _make_signal()
        with patch("settings.settings.SENTIMENT_INGESTION_ENABLED", True):
            with patch(
                "data.sentiment_sources.get_sentiment_source",
                side_effect=RuntimeError("singleton construction failed"),
            ):
                sig._run_multi_source_ingestion(["AAPL"])  # must not raise

    def test_empty_symbol_list_is_a_noop(self):
        sig = _make_signal()
        mock_source = MagicMock()
        with patch("settings.settings.SENTIMENT_INGESTION_ENABLED", True):
            with patch("data.sentiment_sources.get_sentiment_source", return_value=mock_source):
                sig._run_multi_source_ingestion([])
        mock_source.fetch_and_archive.assert_not_called()

    def test_runs_regardless_of_provider_configuration(self):
        """pre_compute() must run multi-source ingestion even when
        FMP_API_KEY is unset (Reddit/GDELT/EDGAR/Yahoo RSS don't need it),
        as long as SENTIMENT_INGESTION_ENABLED is explicitly turned on."""
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        mock_source = MagicMock()
        with patch("settings.settings.FMP_API_KEY", ""):
            with patch("settings.settings.SENTIMENT_INGESTION_ENABLED", True):
                with patch("data.sentiment_sources.get_sentiment_source", return_value=mock_source):
                    sig.pre_compute(universe, ctx)
        mock_source.fetch_and_archive.assert_called_once_with("AAPL")


class TestSentimentCredibilityBlend:
    """Sentiment Pipeline Phase 4 -- credibility-aggregate read + compute() blend."""

    def test_read_aggregate_populates_cache(self):
        sig = _make_signal()
        mock_store_instance = MagicMock()
        mock_store_instance.get_sentiment_aggregate_by_symbol.return_value = {
            "AAPL": {"credibility_weighted_sentiment": 0.5, "bot_activity_ratio": 0.1,
                     "aggregated_source_credibility": 0.8},
        }
        mock_store_cls = MagicMock(return_value=mock_store_instance)
        with patch("data.historical_store.HistoricalStore", mock_store_cls):
            sig._read_sentiment_credibility_aggregate()
        assert sig._sentiment_credibility == {
            "AAPL": {"credibility_weighted_sentiment": 0.5, "bot_activity_ratio": 0.1,
                     "aggregated_source_credibility": 0.8},
        }

    def test_read_aggregate_failure_degrades_to_empty(self):
        sig = _make_signal()
        with patch("data.historical_store.HistoricalStore", side_effect=RuntimeError("db down")):
            sig._read_sentiment_credibility_aggregate()  # must not raise
        assert sig._sentiment_credibility == {}

    def test_pre_compute_populates_context_sentiment_credibility_scores(self):
        sig = _make_signal()
        ctx = _make_context()
        universe = _make_universe(["AAPL"])
        mock_store_instance = MagicMock()
        mock_store_instance.get_sentiment_aggregate_by_symbol.return_value = {
            "AAPL": {"credibility_weighted_sentiment": 0.3, "bot_activity_ratio": 0.0,
                     "aggregated_source_credibility": 1.0},
        }
        mock_store_cls = MagicMock(return_value=mock_store_instance)
        with patch("settings.settings.FMP_API_KEY", ""):
            with patch("data.historical_store.HistoricalStore", mock_store_cls):
                sig.pre_compute(universe, ctx)
        assert ctx.sentiment_credibility_scores == {
            "AAPL": {"credibility_weighted_sentiment": 0.3, "bot_activity_ratio": 0.0,
                     "aggregated_source_credibility": 1.0},
        }

    def test_compute_blends_headline_and_social(self):
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.8}
        # A MEASURED headline score: pre_compute always sets the archive
        # score next to the live one, and compute() blends only then.
        sig._news_archive_scores = {"AAPL": 0.8}
        sig._earnings_dt = {}
        sig._sentiment_credibility = {
            "AAPL": {"credibility_weighted_sentiment": 0.0, "bot_activity_ratio": 0.0,
                     "aggregated_source_credibility": 1.0},
        }
        row = pd.Series({"Symbol": "AAPL", "Ticker": "AAPL"})
        with patch("settings.settings.SENTIMENT_SOCIAL_BLEND_WEIGHT", 0.4):
            out = sig.compute(row, _make_context())
        # 0.6 * 0.8 (headline) + 0.4 * 0.0 (social) = 0.48
        assert abs(out.score - 0.48) < 1e-6
        assert "social blend" in out.explanation

    def test_compute_degrades_to_headline_only_without_social_data(self):
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.6}
        sig._earnings_dt = {}
        sig._sentiment_credibility = {}  # no social documents this cycle
        row = pd.Series({"Symbol": "AAPL", "Ticker": "AAPL"})
        out = sig.compute(row, _make_context())
        assert abs(out.score - 0.6) < 1e-6
        assert "social blend" not in out.explanation

    def test_compute_blend_weight_zero_is_headline_only(self):
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.6}
        sig._news_archive_scores = {"AAPL": 0.6}
        sig._earnings_dt = {}
        sig._sentiment_credibility = {
            "AAPL": {"credibility_weighted_sentiment": 0.9, "bot_activity_ratio": 0.0,
                     "aggregated_source_credibility": 1.0},
        }
        row = pd.Series({"Symbol": "AAPL", "Ticker": "AAPL"})
        with patch("settings.settings.SENTIMENT_SOCIAL_BLEND_WEIGHT", 0.0):
            out = sig.compute(row, _make_context())
        assert abs(out.score - 0.6) < 1e-6

    def test_compute_blend_weight_one_is_social_only(self):
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.6}
        sig._news_archive_scores = {"AAPL": 0.6}
        sig._earnings_dt = {}
        sig._sentiment_credibility = {
            "AAPL": {"credibility_weighted_sentiment": 0.9, "bot_activity_ratio": 0.0,
                     "aggregated_source_credibility": 1.0},
        }
        row = pd.Series({"Symbol": "AAPL", "Ticker": "AAPL"})
        with patch("settings.settings.SENTIMENT_SOCIAL_BLEND_WEIGHT", 1.0):
            out = sig.compute(row, _make_context())
        assert abs(out.score - 0.9) < 1e-6


class TestRegimeGate:
    """is_active_in_regime suppression (mirrors tests/test_rsi2_regime_gate.py)."""

    def test_recession_regime_forces_score_zero(self):
        sig = _make_signal()
        macro = MacroEconomicDTO(
            yield_curve_10y_2y=-0.5, high_yield_oas=8.0, inflation_rate=2.0,
            nominal_10y=4.0, vix_value=15.0,
        )
        assert macro.market_regime == "RECESSION"
        assert sig.is_active_in_regime(macro) is False

    def test_credit_event_regime_forces_score_zero(self):
        sig = _make_signal()
        macro = MacroEconomicDTO(
            yield_curve_10y_2y=0.5, high_yield_oas=7.0, inflation_rate=2.0,
            nominal_10y=4.0, vix_value=15.0,
        )
        assert macro.market_regime == "CREDIT EVENT"
        assert sig.is_active_in_regime(macro) is False

    def test_high_vix_forces_score_zero_even_in_neutral_regime(self):
        sig = _make_signal()
        macro = MacroEconomicDTO(
            yield_curve_10y_2y=0.5, high_yield_oas=2.0, inflation_rate=2.0,
            nominal_10y=4.0, vix_value=35.0,
        )
        assert macro.market_regime in ("NEUTRAL", "RISK ON")
        assert sig.is_active_in_regime(macro) is False

    def test_risk_on_regime_remains_active(self):
        sig = _make_signal()
        macro = MacroEconomicDTO(
            yield_curve_10y_2y=2.0, high_yield_oas=1.5, inflation_rate=2.0,
            nominal_10y=4.0, vix_value=12.0,
        )
        assert sig.is_active_in_regime(macro) is True

    def test_aggregator_suppresses_contribution_during_recession(self):
        """End-to-end: SignalAggregator must zero out this module's contribution
        when macro is RECESSION, even though the raw compute() score is strongly
        positive."""
        registry = SignalRegistry()
        sig = _make_signal()
        sig._news_scores = {"TEST": 0.9}
        sig._earnings_dt = {}
        registry.register(sig)

        bar = MarketBarDTO(datetime.now(), "TEST", 100.0, 100.0, 100.0, 100.0, 1000)
        fundamentals = FundamentalDataDTO(
            ticker="TEST", company_name="Test Corp", sector="Technology",
            pe_ratio=15.0, pb_ratio=1.5, book_value=50.0, eps_trailing=5.0,
            dividend_yield=0.02, dividend_growth_rate=0.05, payout_ratio=0.30,
        )
        row = pd.Series({"Symbol": "TEST", "Ticker": "TEST"})

        # Sanity check: in isolation (no regime gate), this row scores high.
        benign_macro = MacroEconomicDTO(0.5, 2.0, 2.0, 4.0, vix_value=15.0)
        benign_context = SignalContext(bar=bar, fundamentals=fundamentals, macro=benign_macro)
        raw_output = sig.compute(row, benign_context)
        assert raw_output.score > 0.5

        # Now run through the aggregator under a RECESSION macro.
        recession_macro = MacroEconomicDTO(-0.5, 8.0, 2.0, 4.0, vix_value=15.0)
        recession_context = SignalContext(bar=bar, fundamentals=fundamentals, macro=recession_macro)
        aggregator = SignalAggregator(registry, weights={"news_catalyst": 10.0})

        final_score, score_log, warnings, details, outputs, _meta = aggregator.aggregate(
            row, recession_context
        )

        # Base neutral score is 50.0; the gated module must contribute nothing
        # to the aggregate score or explainer log, even though compute() itself
        # still ran (outputs retains the raw, ungated score for introspection).
        assert final_score == 50.0
        assert not any("News sentiment" in line for line in score_log)
        assert "news_catalyst" in outputs  # raw compute() output is preserved
        assert outputs["news_catalyst"].score > 0.5  # but never reaches the score/log


class TestSettings:
    def test_news_lookback_days_positive(self):
        from settings import settings
        assert settings.NEWS_LOOKBACK_DAYS > 0

    def test_finbert_enabled_is_bool(self):
        from settings import settings
        assert isinstance(settings.FINBERT_ENABLED, bool)

    def test_finbert_batch_size_positive(self):
        from settings import settings
        assert isinstance(settings.FINBERT_BATCH_SIZE, int)
        assert settings.FINBERT_BATCH_SIZE > 0

    def test_finbert_score_cache_enabled_is_bool(self):
        from settings import settings
        assert isinstance(settings.FINBERT_SCORE_CACHE_ENABLED, bool)

    def test_suppress_hours_positive(self):
        from settings import settings
        assert settings.NEWS_EARNINGS_SUPPRESS_HOURS > 0

    def test_dampen_days_positive(self):
        from settings import settings
        assert settings.NEWS_EARNINGS_DAMPEN_DAYS > 0

    def test_suppress_less_than_dampen(self):
        from settings import settings
        # Suppress window (hours) should be less than dampen window (hours)
        assert settings.NEWS_EARNINGS_SUPPRESS_HOURS < settings.NEWS_EARNINGS_DAMPEN_DAYS * 24


# ===========================================================================
# TestGetSymbolNewsCatalystDetails
# ===========================================================================

class TestGetSymbolNewsCatalystDetails:
    """get_symbol_news_catalyst_details() -- the on-demand, per-request
    detail bundle consumed by api/metrics_api.py's GET
    /metrics/sentiment/{symbol}. Covers the specific bugs a prior broken
    attempt at this function shipped: a dropped source_breakdown, an
    unconditional FinBERT pipeline load ignoring FINBERT_ENABLED=False, and
    a "source" key instead of "publisher"."""

    def test_empty_headlines_returns_honest_shape(self):
        """No headlines, no earnings date -> normal/1.0 earnings_catalyst,
        raw_sentiment_avg/dampened_sentiment_score both None (never a
        fabricated 0.0 -- CONSTRAINT #4)."""
        with patch("signals.news_catalyst.fetch_company_headlines", return_value=[]):
            with patch("signals.news_catalyst.fetch_next_earnings_any", return_value=None):
                result = get_symbol_news_catalyst_details("aapl")

        assert result["symbol"] == "AAPL"
        assert result["headlines"] == []
        assert result["earnings_catalyst"]["status"] == "normal"
        assert result["earnings_catalyst"]["multiplier"] == 1.0
        assert result["earnings_catalyst"]["next_earnings_date"] is None
        assert result["earnings_catalyst"]["hours_to_earnings"] is None
        assert result["provider_used"] == "none"
        assert result["source_breakdown"] == {}
        assert result["raw_sentiment_avg"] is None
        assert result["dampened_sentiment_score"] is None

    def test_with_headlines_populates_publisher_and_source_breakdown(self):
        """Real bug-regression coverage: the returned headline dicts use a
        "publisher" key (not "source"), and source_breakdown is actually
        included in the return value (a prior broken version computed it
        and silently dropped it)."""
        headlines = [
            {
                "headline": "Apple beats and raises guidance",
                "datetime": 2000,
                "url": "https://example.com/1",
                "source": "example.com",
                "_provider": "fmp",
            },
            {
                "headline": "Apple faces new lawsuit",
                "datetime": 1000,
                "url": "https://example.com/2",
                "source": "example.com",
                "_provider": "fmp",
            },
        ]
        distributions = [
            {"positive": 0.8, "neutral": 0.15, "negative": 0.05},
            {"positive": 0.1, "neutral": 0.2, "negative": 0.7},
        ]
        with patch("signals.news_catalyst.fetch_company_headlines", return_value=headlines):
            with patch("signals.news_catalyst.fetch_next_earnings_any", return_value=None):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    with patch("signals.news_catalyst.score_headlines", return_value=distributions):
                        result = get_symbol_news_catalyst_details("AAPL")

        assert result["provider_used"] == "fmp"
        assert len(result["headlines"]) == 2
        # Most-recent (datetime=2000) sorts first.
        assert result["headlines"][0]["title"] == "Apple beats and raises guidance"
        assert result["headlines"][0]["publisher"] == "example.com"
        assert result["headlines"][0]["probabilities"] == {
            "positive": 0.8, "neutral": 0.15, "negative": 0.05
        }
        assert result["headlines"][0]["score"] == pytest.approx(0.75)
        assert result["source_breakdown"] == {"example.com": 2}
        assert result["raw_sentiment_avg"] == pytest.approx((0.75 + (0.1 - 0.7)) / 2)
        assert result["dampened_sentiment_score"] == pytest.approx(
            result["raw_sentiment_avg"] * result["earnings_catalyst"]["multiplier"]
        )

    def test_max_headlines_caps_to_most_recent(self):
        """Three real headlines, max_headlines=2 -> only the two most
        recent (by "datetime") come back."""
        headlines = [
            {"headline": "oldest", "datetime": 100, "source": "a", "_provider": "fmp"},
            {"headline": "newest", "datetime": 300, "source": "a", "_provider": "fmp"},
            {"headline": "middle", "datetime": 200, "source": "a", "_provider": "fmp"},
        ]
        distributions = [
            {"positive": 0.5, "neutral": 0.3, "negative": 0.2},
            {"positive": 0.5, "neutral": 0.3, "negative": 0.2},
        ]
        with patch("signals.news_catalyst.fetch_company_headlines", return_value=headlines):
            with patch("signals.news_catalyst.fetch_next_earnings_any", return_value=None):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    with patch("signals.news_catalyst.score_headlines", return_value=distributions):
                        result = get_symbol_news_catalyst_details("AAPL", max_headlines=2)

        titles = [h["title"] for h in result["headlines"]]
        assert titles == ["newest", "middle"]

    def test_earnings_within_suppress_window_reports_suppressed(self):
        soon = datetime.now(timezone.utc) + timedelta(hours=10)
        with patch("signals.news_catalyst.fetch_company_headlines", return_value=[]):
            with patch("signals.news_catalyst.fetch_next_earnings_any", return_value=soon):
                result = get_symbol_news_catalyst_details("AAPL")
        assert result["earnings_catalyst"]["status"] == "suppressed"
        assert result["earnings_catalyst"]["multiplier"] == 0.0
        assert result["earnings_catalyst"]["next_earnings_date"] == soon.strftime("%Y-%m-%d")

    def test_earnings_within_dampen_window_reports_dampened(self):
        soon = datetime.now(timezone.utc) + timedelta(days=3)
        with patch("signals.news_catalyst.fetch_company_headlines", return_value=[]):
            with patch("signals.news_catalyst.fetch_next_earnings_any", return_value=soon):
                result = get_symbol_news_catalyst_details("AAPL")
        assert result["earnings_catalyst"]["status"] == "dampened"
        assert result["earnings_catalyst"]["multiplier"] == 0.5

    def test_finbert_disabled_never_loads_pipeline(self):
        """FINBERT_ENABLED=False MUST route through the lexicon path --
        _get_finbert_pipeline() must never even be called. A prior broken
        version called it unconditionally, ignoring the operator's explicit
        lexicon-only override."""
        headlines = [
            {
                "headline": "Apple beats and raises guidance",
                "datetime": 5000,
                "source": "example.com",
                "_provider": "fmp",
            },
        ]
        with patch("settings.settings.FINBERT_ENABLED", False):
            with patch("signals.news_catalyst.fetch_company_headlines", return_value=headlines):
                with patch("signals.news_catalyst.fetch_next_earnings_any", return_value=None):
                    with patch("signals.news_catalyst._get_finbert_pipeline") as mock_pipeline:
                        with patch("settings.settings.FINBERT_SCORE_CACHE_ENABLED", False):
                            result = get_symbol_news_catalyst_details("AAPL")

        mock_pipeline.assert_not_called()
        assert result["headlines"][0]["title"] == "Apple beats and raises guidance"
        # Lexicon path still produces a real signed score for this
        # positive-keyword headline.
        assert result["headlines"][0]["score"] > 0.0

    def test_never_raises_degrades_to_empty_shape(self):
        """CONSTRAINT #6: any unexpected failure inside the function body
        must degrade to the honest empty shape, never propagate."""
        with patch(
            "signals.news_catalyst.fetch_next_earnings_any",
            side_effect=RuntimeError("simulated failure"),
        ):
            result = get_symbol_news_catalyst_details("AAPL")

        assert result["symbol"] == "AAPL"
        assert result["headlines"] == []
        assert result["earnings_catalyst"]["status"] == "normal"
        assert result["provider_used"] == "none"
        assert result["raw_sentiment_avg"] is None

    def test_provider_used_none_when_no_provider_tag_present(self):
        """Defensive: if a headline batch somehow carries no "_provider"
        tag, provider_used degrades to "none" rather than raising a
        KeyError."""
        headlines = [{"headline": "untagged headline", "datetime": 100, "source": "a"}]
        distributions = [{"positive": 0.5, "neutral": 0.3, "negative": 0.2}]
        with patch("signals.news_catalyst.fetch_company_headlines", return_value=headlines):
            with patch("signals.news_catalyst.fetch_next_earnings_any", return_value=None):
                with patch("signals.news_catalyst._get_finbert_pipeline", return_value=None):
                    with patch("signals.news_catalyst.score_headlines", return_value=distributions):
                        result = get_symbol_news_catalyst_details("AAPL")
        assert result["provider_used"] == "none"


class TestFinbertOpenMPCoexistence:
    """Regression coverage for docs/known_issues/pytorch_lightgbm_libomp_collision.md.

    Runs in a FRESH interpreter under a hard timeout, not in the pytest worker.

    The bug is about process-level OpenMP state (load FinBERT, then train LightGBM, then run a
    multi-threaded torch op), so an in-process version depends on whatever earlier tests left in
    its xdist worker: spec-less ``tensorflow`` stubs from other test modules made transformers'
    ``find_spec`` probe raise, and torch/LightGBM may or may not already be initialised. It can also
    deadlock for real. On the 2-vCPU GitHub runner it hung one worker until
    ``--timeout-method=thread`` killed the whole process, and that shard then never finished
    (run 40970530096, 2026-10-29). In a child process a hang or a SIGSEGV fails this one test, in at
    most ``_TIMEOUT_S`` seconds, with the child's output attached.

    Limit: the child inherits the environment. With ``OMP_THREAD_LIMIT=1`` (what ``make local-ci``
    sets for its xdist steps) torch's default thread count is already 1, so the ``== 1`` check
    cannot catch a removed ``torch.set_num_threads(1)`` there; it does when the variable is unset
    (verified by deleting that call). The hang and SIGSEGV checks do not depend on it.
    """

    _TIMEOUT_S = 120

    _CHILD = """
import importlib.machinery
import sys
import types
from unittest.mock import MagicMock
import numpy as np
import signals.news_catalyst as nc

# Stub transformers in sys.modules instead of patch("transformers.pipeline"):
# patch() resolves transformers.pipeline before the loader runs, which imports
# torch ahead of the loader's lightgbm-first ordering and leaves the loader bound
# to the real HuggingFace pipeline (it then tries to download FinBERT).
fake_transformers = types.ModuleType("transformers")
fake_transformers.__spec__ = importlib.machinery.ModuleSpec("transformers", None)
sentinel_pipe = MagicMock(name="finbert_pipeline_sentinel")
fake_transformers.pipeline = MagicMock(return_value=sentinel_pipe)
sys.modules["transformers"] = fake_transformers

# The loader itself must run first: it imports lightgbm, then torch, and caps
# torch to one thread. Importing either here beforehand would hide a regression.
pipe = nc._get_finbert_pipeline()
assert pipe is sentinel_pipe, f"FinBERT loader did not use the stubbed pipeline (got {pipe!r})"

import lightgbm as lgb
import torch
import torch.nn as nn

assert torch.get_num_threads() == 1, f"torch intra-op threads = {torch.get_num_threads()}, expected 1"

# LightGBM train + predict after the FinBERT loader must not SIGSEGV
X = np.random.randn(40, 5).astype(np.float32)
y = np.random.randn(40).astype(np.float32)
booster = lgb.train({"verbosity": -1, "num_threads": 2}, lgb.Dataset(X, label=y), num_boost_round=3)
assert booster.predict(X).shape == (40,)

# A PyTorch multi-op forward pass after LightGBM must not deadlock
out = torch.softmax(nn.Linear(5, 3)(torch.randn(4, 5)), dim=-1)
assert out.shape == (4, 3)
print("COEXIST_OK")
"""

    def test_get_finbert_pipeline_caps_torch_threads_and_coexists_with_lightgbm(self):
        import importlib.util
        import subprocess
        from pathlib import Path

        # find_spec, not importorskip: importing torch here would put it in the pytest worker,
        # which is exactly the shared state this test avoids.
        for dep in ("torch", "lightgbm"):
            if importlib.util.find_spec(dep) is None:
                pytest.skip(f"{dep} is not installed")

        def _text(blob) -> str:
            if blob is None:
                return ""
            return blob.decode("utf-8", "replace") if isinstance(blob, bytes) else blob

        repo_root = Path(__file__).resolve().parents[1]
        try:
            proc = subprocess.run(
                [sys.executable, "-c", self._CHILD],
                cwd=repo_root,
                capture_output=True,
                text=True,
                timeout=self._TIMEOUT_S,
            )
        except subprocess.TimeoutExpired as exc:
            pytest.fail(
                f"torch + LightGBM coexistence check hung for {self._TIMEOUT_S}s (OpenMP deadlock; see "
                "docs/known_issues/pytorch_lightgbm_libomp_collision.md).\n"
                f"stdout:\n{_text(exc.stdout)[-1500:]}\nstderr:\n{_text(exc.stderr)[-1500:]}"
            )

        assert proc.returncode == 0, (
            f"child exited with status {proc.returncode} "
            "(a negative number is a fatal signal, e.g. -11 = SIGSEGV).\n"
            f"stdout:\n{proc.stdout[-1500:]}\nstderr:\n{proc.stderr[-1500:]}"
        )
        assert "COEXIST_OK" in proc.stdout



# ===========================================================================
# Graduated degrade of the headline/social blend
# ===========================================================================

class TestHeadlineSocialGraduatedDegrade:
    """compute() used to blend 0.6*headline + 0.4*social even when the
    headline score was the unmeasured 0.0 placeholder, diluting a real
    social reading by 40%. Now: both measured -> blend; one measured ->
    that one alone; neither -> the existing "no signal" 0.0."""

    def _social(self, value):
        return {"AAPL": {"credibility_weighted_sentiment": value, "bot_activity_ratio": 0.0,
                         "aggregated_source_credibility": 1.0}}

    def test_unmeasured_headline_with_social_is_social_alone(self):
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.0}          # zero-headline placeholder
        sig._news_archive_scores = {"AAPL": float("nan")}  # honest: unmeasured
        sig._sentiment_credibility = self._social(0.5)
        row = pd.Series({"Symbol": "AAPL"})
        with patch("settings.settings.SENTIMENT_SOCIAL_BLEND_WEIGHT", 0.4):
            out = sig.compute(row, _make_context())
        # Old: 0.6*0.0 + 0.4*0.5 = 0.20. New: 0.5.
        assert out.score == pytest.approx(0.5)
        assert "social blend" not in out.explanation

    def test_no_provider_at_all_with_social_is_social_alone(self):
        """No headline provider configured: _news_scores and the archive are
        both empty for the symbol."""
        sig = _make_signal()
        sig._sentiment_credibility = self._social(-0.3)
        out = sig.compute(pd.Series({"Symbol": "AAPL"}), _make_context())
        assert out.score == pytest.approx(-0.3)

    def test_measured_headline_without_social_is_headline_alone(self):
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.7}
        sig._news_archive_scores = {"AAPL": 0.7}
        out = sig.compute(pd.Series({"Symbol": "AAPL"}), _make_context())
        assert out.score == pytest.approx(0.7)

    def test_nan_social_with_measured_headline_is_headline_alone(self):
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.7}
        sig._news_archive_scores = {"AAPL": 0.7}
        sig._sentiment_credibility = self._social(float("nan"))
        out = sig.compute(pd.Series({"Symbol": "AAPL"}), _make_context())
        assert out.score == pytest.approx(0.7)

    def test_both_measured_blends(self):
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.5}
        sig._news_archive_scores = {"AAPL": 0.5}
        sig._sentiment_credibility = self._social(-0.5)
        with patch("settings.settings.SENTIMENT_SOCIAL_BLEND_WEIGHT", 0.4):
            out = sig.compute(pd.Series({"Symbol": "AAPL"}), _make_context())
        # 0.6*0.5 + 0.4*(-0.5) = 0.10
        assert out.score == pytest.approx(0.10)
        assert "social blend" in out.explanation

    def test_neither_measured_is_the_existing_no_signal_result(self):
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.0}
        sig._news_archive_scores = {"AAPL": float("nan")}
        out = sig.compute(pd.Series({"Symbol": "AAPL"}), _make_context())
        assert out.score == 0.0
        assert out.confidence == 0.5
        assert "neutral" in out.explanation

    def test_live_score_matches_archived_score(self):
        """compute() and _build_archive_scores now apply the same rule."""
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.0}
        sig._news_archive_scores = {"AAPL": float("nan")}
        sig._sentiment_credibility = self._social(0.5)
        with patch("settings.settings.SENTIMENT_SOCIAL_BLEND_WEIGHT", 0.4):
            live = sig.compute(pd.Series({"Symbol": "AAPL"}), _make_context()).score
            archived = sig._build_archive_scores(["AAPL"])["AAPL"]
        assert live == pytest.approx(archived)


# ===========================================================================
# Date-only earnings dates = end of that US session
# ===========================================================================

def _fixed_now_datetime(fixed_utc):
    """A datetime subclass whose now() is pinned, for patching
    signals.news_catalyst.datetime (fromisoformat/combine still work)."""
    class _FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_utc.astimezone(tz) if tz is not None else fixed_utc.replace(tzinfo=None)
    return _FixedDateTime


class TestEarningsDateOnlySessionClose:

    def test_date_only_is_16_00_new_york_in_utc(self):
        from signals.news_catalyst import _parse_earnings_datetime
        # November: EST (UTC-5) -> 21:00 UTC. July: EDT (UTC-4) -> 20:00 UTC.
        assert _parse_earnings_datetime("2026-11-20") == datetime(2026, 11, 20, 21, 0, tzinfo=timezone.utc)
        assert _parse_earnings_datetime("2026-07-20") == datetime(2026, 7, 20, 20, 0, tzinfo=timezone.utc)

    def test_value_with_a_time_is_unchanged(self):
        from signals.news_catalyst import _parse_earnings_datetime
        assert _parse_earnings_datetime("2026-11-20 08:30:00") == datetime(2026, 11, 20, 8, 30, tzinfo=timezone.utc)
        assert _parse_earnings_datetime("2026-11-20T13:00:00+00:00") == datetime(2026, 11, 20, 13, 0, tzinfo=timezone.utc)

    def test_unparseable_is_none(self):
        from signals.news_catalyst import _parse_earnings_datetime
        assert _parse_earnings_datetime("not-a-date") is None
        assert _parse_earnings_datetime("") is None

    def _next_earnings_at(self, now_utc, rows):
        with patch("signals.news_catalyst.datetime", _fixed_now_datetime(now_utc)):
            with patch("settings.settings.FMP_NEWS_ENABLED", True):
                with patch("settings.settings.FMP_API_KEY", "test-fmp-key"):
                    with patch("data.fmp_feeds_company.fetch_earnings_rows", return_value=rows):
                        return fetch_next_earnings_any("AAPL")

    def test_report_49h_away_is_dampened_not_suppressed(self):
        """Hand-worked: now = 2026-11-18 20:00 UTC; report "2026-11-20"
        (after the close = 21:00 UTC). Hours to earnings = 49 > 48 ->
        multiplier 0.5 (dampen). Read as 00:00 UTC it was 28h away ->
        multiplier 0.0 (suppressed)."""
        now = datetime(2026, 11, 18, 20, 0, tzinfo=timezone.utc)
        nxt = self._next_earnings_at(now, [{"event_date": "2026-11-20"}])
        assert nxt == datetime(2026, 11, 20, 21, 0, tzinfo=timezone.utc)
        assert (nxt - now).total_seconds() / 3600.0 == pytest.approx(49.0)
        assert _earnings_proximity_multiplier(nxt, now, 48.0, 7.0) == 0.5

    def test_yesterdays_after_close_report_stays_in_post_window(self):
        """Hand-worked: report "2026-11-20" after the close (21:00 UTC);
        now = 2026-11-21 14:00 UTC (9am ET next day), 17h after it. It is
        kept (>= now-24h) and dampened 0.5 (post-earnings window). Read as
        00:00 UTC it was 38h old, dropped by the filter -> None -> 1.0."""
        now = datetime(2026, 11, 21, 14, 0, tzinfo=timezone.utc)
        nxt = self._next_earnings_at(
            now, [{"event_date": "2026-11-20"}, {"event_date": "2027-02-19"}]
        )
        assert nxt == datetime(2026, 11, 20, 21, 0, tzinfo=timezone.utc)
        assert _earnings_proximity_multiplier(nxt, now, 48.0, 7.0) == 0.5

    def test_report_more_than_24h_past_is_dropped(self):
        now = datetime(2026, 11, 21, 22, 0, tzinfo=timezone.utc)  # 25h after 21:00 UTC
        nxt = self._next_earnings_at(
            now, [{"event_date": "2026-11-20"}, {"event_date": "2027-02-19"}]
        )
        assert nxt == datetime(2027, 2, 19, 21, 0, tzinfo=timezone.utc)


# ===========================================================================
# Round-3 bottleneck fixes: parallel fetch pass, earnings-rows cache, no sleep
# ===========================================================================

class TestParallelHeadlinePass:
    """The network phase runs on a thread pool; scoring and writes stay
    serial in symbol order, so results equal the one-worker serial path."""

    SYMBOLS = ["AAPL", "MSFT", "BOOM", "GOOG", "HEADX", "NVDA"]
    # Fixed once so the serial and parallel runs see the same earnings date.
    _NOW = datetime.now(timezone.utc)

    def _run(self, workers):
        import signals.news_catalyst as nc

        now = self._NOW

        def _earnings(symbol):
            if symbol == "BOOM":
                raise RuntimeError("earnings boom")
            if symbol == "MSFT":
                return now + timedelta(days=3)  # dampen window
            return None

        def _headlines(symbol, lookback):
            if symbol == "HEADX":
                raise RuntimeError("headline boom")
            if symbol == "GOOG":
                return []
            return [
                {"headline": f"{symbol} beats and raises guidance"},
                {"headline": f"{symbol} faces lawsuit and losses"},
                {"headline": f"{symbol} record strong growth"},
            ]

        sig = _make_signal()
        ctx = _make_context()
        with patch.object(nc, "_NEWS_FETCH_MAX_WORKERS", workers), \
             patch("settings.settings.FMP_NEWS_ENABLED", True), \
             patch("settings.settings.FMP_API_KEY", "k"), \
             patch("settings.settings.FINBERT_ENABLED", False), \
             patch("signals.news_catalyst.fetch_next_earnings_any", side_effect=_earnings), \
             patch("signals.news_catalyst.fetch_company_headlines", side_effect=_headlines):
            sig._score_via_provider(list(self.SYMBOLS), ctx)
        return sig, ctx

    @staticmethod
    def _norm(d):
        return [(k, "nan" if isinstance(v, float) and math.isnan(v) else v) for k, v in d.items()]

    def test_parallel_matches_serial_including_failures(self):
        serial, serial_ctx = self._run(1)
        parallel, parallel_ctx = self._run(4)
        # Same values AND same insertion order.
        assert self._norm(parallel._news_scores) == self._norm(serial._news_scores)
        assert self._norm(parallel._news_archive_scores) == self._norm(serial._news_archive_scores)
        assert list(parallel._earnings_dt.items()) == list(serial._earnings_dt.items())
        assert parallel_ctx.news_sentiment_scores == serial_ctx.news_sentiment_scores
        assert parallel_ctx.earnings_dates == serial_ctx.earnings_dates

    def test_failure_semantics_preserved(self):
        sig, _ = self._run(4)
        # Earnings fetch raised: neutral live score, NaN archive, no earnings entry.
        assert sig._news_scores["BOOM"] == 0.0
        assert math.isnan(sig._news_archive_scores["BOOM"])
        assert "BOOM" not in sig._earnings_dt
        # Headline fetch raised after earnings returned: earnings kept.
        assert sig._news_scores["HEADX"] == 0.0
        assert math.isnan(sig._news_archive_scores["HEADX"])
        assert "HEADX" in sig._earnings_dt and sig._earnings_dt["HEADX"] is None
        # Zero headlines: neutral live, NaN archive.
        assert sig._news_scores["GOOG"] == 0.0
        assert math.isnan(sig._news_archive_scores["GOOG"])
        assert list(sig._news_scores) == self.SYMBOLS

    def test_no_sleep_in_pass(self):
        with patch("time.sleep") as mock_sleep:
            self._run(4)
            self._run(1)
        mock_sleep.assert_not_called()


class TestEarningsRowsCache:
    def _future_rows(self, days=5):
        d = (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%d")
        return [{"symbol": "AAPL", "event_date": d, "source": "fmp"}]

    def test_two_pre_compute_runs_fetch_once_per_symbol(self):
        rows = self._future_rows()
        universe = _make_universe(["AAPL", "MSFT", "GOOG"])
        with patch("settings.settings.FMP_NEWS_ENABLED", True), \
             patch("settings.settings.FMP_API_KEY", "k"), \
             patch("settings.settings.FINBERT_ENABLED", False), \
             patch("data.fmp_client.stock_news", return_value=[]), \
             patch("data.fmp_feeds_company.fetch_earnings_rows", return_value=rows) as mock_rows:
            for _ in range(2):
                sig = _make_signal()
                sig.pre_compute(universe, _make_context())
                assert sig._earnings_dt["AAPL"] is not None
        called = sorted(c.args[0] for c in mock_rows.call_args_list)
        assert called == ["AAPL", "GOOG", "MSFT"]

    def test_expired_ttl_refetches(self):
        import signals.news_catalyst as nc

        rows = self._future_rows()
        with patch("settings.settings.FMP_NEWS_ENABLED", True), \
             patch("settings.settings.FMP_API_KEY", "k"), \
             patch("data.fmp_feeds_company.fetch_earnings_rows", return_value=rows) as mock_rows:
            assert fetch_next_earnings_any("AAPL") is not None
            assert fetch_next_earnings_any("aapl") is not None  # key is upper-cased
            assert mock_rows.call_count == 1
            with patch.object(nc, "_EARNINGS_ROWS_CACHE_TTL_SECONDS", 0.0):
                assert fetch_next_earnings_any("AAPL") is not None
            assert mock_rows.call_count == 2

    def test_et_date_change_refetches(self):
        """An entry made yesterday (ET) is refetched today even inside the TTL."""
        import signals.news_catalyst as nc

        rows = self._future_rows()
        with patch("settings.settings.FMP_NEWS_ENABLED", True), \
             patch("settings.settings.FMP_API_KEY", "k"), \
             patch("data.fmp_feeds_company.fetch_earnings_rows", return_value=rows) as mock_rows:
            assert fetch_next_earnings_any("AAPL") is not None
            ts, day, cached = nc._EARNINGS_ROWS_CACHE["AAPL"]
            nc._EARNINGS_ROWS_CACHE["AAPL"] = (ts, day - timedelta(days=1), cached)
            assert fetch_next_earnings_any("AAPL") is not None
            assert mock_rows.call_count == 2

    def test_failure_not_cached(self):
        rows = self._future_rows()
        with patch("settings.settings.FMP_NEWS_ENABLED", True), \
             patch("settings.settings.FMP_API_KEY", "k"):
            with patch("data.fmp_feeds_company.fetch_earnings_rows",
                       side_effect=RuntimeError("boom")):
                assert fetch_next_earnings_any("AAPL") is None
            # strict=True failure shape (None) is not cached either.
            with patch("data.fmp_feeds_company.fetch_earnings_rows", return_value=None):
                assert fetch_next_earnings_any("AAPL") is None
            with patch("data.fmp_feeds_company.fetch_earnings_rows",
                       return_value=rows) as mock_rows:
                assert fetch_next_earnings_any("AAPL") is not None
                assert fetch_next_earnings_any("AAPL") is not None
            assert mock_rows.call_count == 1

    def test_empty_success_is_cached(self):
        with patch("settings.settings.FMP_NEWS_ENABLED", True), \
             patch("settings.settings.FMP_API_KEY", "k"), \
             patch("data.fmp_feeds_company.fetch_earnings_rows", return_value=[]) as mock_rows:
            assert fetch_next_earnings_any("AAPL") is None
            assert fetch_next_earnings_any("AAPL") is None
        assert mock_rows.call_count == 1

    def test_now_relative_filter_evaluated_at_call_time(self):
        """Cached raw rows are re-filtered against the call-time clock: a row
        that has aged past the 24h grace is no longer returned."""
        import signals.news_catalyst as nc

        rows = self._future_rows(days=5)
        with patch("settings.settings.FMP_NEWS_ENABLED", True), \
             patch("settings.settings.FMP_API_KEY", "k"), \
             patch("data.fmp_feeds_company.fetch_earnings_rows", return_value=rows):
            assert fetch_next_earnings_any("AAPL") is not None
            real_dt = nc.datetime

            class _Later(real_dt):
                @classmethod
                def now(cls, tz=None):
                    return real_dt.now(tz) + timedelta(days=10)

            with patch.object(nc, "datetime", _Later):
                assert fetch_next_earnings_any("AAPL") is None


def test_finbert_loads_from_the_local_cache_without_network(monkeypatch):
    """Review 2026-11-23: every process start sent HEAD/GET requests to
    huggingface.co. A cached model is loaded from its local snapshot path."""
    import importlib.machinery
    import types

    import signals.news_catalyst as nc

    fake_tf = types.ModuleType("transformers")
    fake_tf.__spec__ = importlib.machinery.ModuleSpec("transformers", None)
    fake_tf.pipeline = MagicMock(return_value="PIPE")
    fake_hub = types.ModuleType("huggingface_hub")
    fake_hub.__spec__ = importlib.machinery.ModuleSpec("huggingface_hub", None)
    fake_hub.snapshot_download = MagicMock(return_value="/cache/finbert")
    monkeypatch.setitem(sys.modules, "transformers", fake_tf)
    monkeypatch.setitem(sys.modules, "huggingface_hub", fake_hub)
    # Keep real torch/lightgbm out of the pytest worker (see
    # TestFinbertOpenMPCoexistence): the loader imports both first.
    for name in ("torch", "lightgbm"):
        stub = types.ModuleType(name)
        stub.__spec__ = importlib.machinery.ModuleSpec(name, None)
        stub.set_num_threads = lambda n: None
        monkeypatch.setitem(sys.modules, name, stub)
    monkeypatch.setattr(nc, "_FINBERT_PIPELINE", None)
    monkeypatch.setattr(nc, "_FINBERT_LOAD_ATTEMPTED", False)

    assert nc._get_finbert_pipeline() == "PIPE"
    fake_hub.snapshot_download.assert_called_once_with("ProsusAI/finbert", local_files_only=True)
    kwargs = fake_tf.pipeline.call_args.kwargs
    assert kwargs["model"] == "/cache/finbert" and kwargs["tokenizer"] == "/cache/finbert"


# ===========================================================================
# Audit f0210: social sentiment honours the earnings-proximity gate
# ===========================================================================

class TestSocialScoreHonoursEarningsProximity:
    def _sig(self, hours_to_earnings, headline=None, social=0.8):
        sig = _make_signal()
        sig._earnings_dt = {
            "AAPL": datetime.now(timezone.utc) + timedelta(hours=hours_to_earnings)
        }
        sig._sentiment_credibility = {"AAPL": {"credibility_weighted_sentiment": social}}
        if headline is None:
            sig._news_scores = {"AAPL": 0.0}
            sig._news_archive_scores = {"AAPL": float("nan")}
        else:
            sig._news_scores = {"AAPL": headline}
            sig._news_archive_scores = {"AAPL": headline}
        return sig

    def _row(self):
        return pd.Series({"Symbol": "AAPL"})

    def test_social_only_score_is_suppressed_inside_the_suppress_window(self):
        sig = self._sig(hours_to_earnings=10)
        assert sig.compute(self._row(), _make_context()).score == pytest.approx(0.0)

    def test_social_only_score_is_dampened_in_the_dampen_window(self):
        sig = self._sig(hours_to_earnings=24 * 5)
        assert sig.compute(self._row(), _make_context()).score == pytest.approx(0.4)

    def test_far_from_earnings_is_unchanged(self):
        sig = self._sig(hours_to_earnings=24 * 60)
        assert sig.compute(self._row(), _make_context()).score == pytest.approx(0.8)

    def test_blend_damps_the_social_half_only_the_headline_half_is_already_damped(self):
        # headline_score 0.3 was multiplied by 0.5 in pre_compute already.
        sig = self._sig(hours_to_earnings=24 * 5, headline=0.3)
        hw, sw = __import__("signals.news_catalyst", fromlist=["x"])._resolve_social_blend_weights()
        out = sig.compute(self._row(), _make_context())
        assert out.score == pytest.approx(hw * 0.3 + sw * 0.8 * 0.5)

    def test_archive_scores_match_the_live_blend(self):
        sig = self._sig(hours_to_earnings=10)
        assert sig._build_archive_scores(["AAPL"])["AAPL"] == pytest.approx(0.0)
        sig = self._sig(hours_to_earnings=24 * 60)
        assert sig._build_archive_scores(["AAPL"])["AAPL"] == pytest.approx(0.8)

    def test_unknown_earnings_date_is_full_strength(self):
        sig = _make_signal()
        sig._news_scores = {"AAPL": 0.0}
        sig._news_archive_scores = {"AAPL": float("nan")}
        sig._sentiment_credibility = {"AAPL": {"credibility_weighted_sentiment": 0.8}}
        assert sig.compute(self._row(), _make_context()).score == pytest.approx(0.8)
