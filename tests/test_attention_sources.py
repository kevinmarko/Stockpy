"""
tests/test_attention_sources.py
================================
Unit tests for data/attention_sources.py (Wikipedia-pageviews investor
attention feature, follow-on branch to PR #416/#417).

All HTTP/API calls are monkeypatched; no real network requests are made.
"""
from __future__ import annotations

import math
from datetime import datetime, timezone
from unittest.mock import MagicMock, patch

import pytest

from data.attention_sources import (
    WikipediaPageviewsSource,
    _abnormal_attention_score,
    _fetch_pytrends_attention_score,
    compute_attention_score,
    compute_attention_scores_for_universe,
    resolve_article_title,
    _strip_legal_suffix,
)
from settings import settings


@pytest.fixture(autouse=True)
def _reset_attention_state(monkeypatch):
    from data import google_trends_client
    from data.attention_sources import reset_attention_caches
    reset_attention_caches()
    # The pytrends overlay takes a turn on google_trends_client's shared
    # spacing and feeds its failure counter: start each test with a fresh
    # budget and no real sleeps.
    google_trends_client.reset_limiter_state()
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
    yield
    reset_attention_caches()
    google_trends_client.reset_limiter_state()


# ---------------------------------------------------------------------------
# resolve_article_title
# ---------------------------------------------------------------------------

class TestResolveArticleTitle:
    def test_ticker_only_when_no_company_name(self):
        assert resolve_article_title("AAPL") == ["AAPL"]

    def test_company_name_first_and_ticker_not_tried_when_name_present(self):
        assert resolve_article_title("AAPL", "Apple Inc.") == ["Apple Inc."]

    def test_short_or_word_tickers_never_used_as_article_title(self):
        """f0767: F, T, V, CAT, KEY, NOW, PLAY resolve to unrelated articles."""
        for sym in ("F", "T", "V", "CAT", "KEY", "NOW", "PLAY"):
            assert resolve_article_title(sym) == []
        assert resolve_article_title("F", "Ford Motor Company") == ["Ford Motor Company", "Ford Motor"]

    def test_placeholder_company_name_excluded(self):
        # placeholder name + a 3-letter ticker -> no safe candidate at all
        assert resolve_article_title("XYZ", "Unknown Asset") == []
        assert resolve_article_title("ABCD", "Unknown Asset") == ["ABCD"]

    def test_company_name_identical_to_ticker_not_duplicated(self):
        assert resolve_article_title("AAPL", "AAPL") == ["AAPL"]

    def test_empty_symbol_no_company_name(self):
        assert resolve_article_title("", None) == []


# ---------------------------------------------------------------------------
# _abnormal_attention_score -- deterministic transform math
# ---------------------------------------------------------------------------

def _series(baseline_value: float, recent_value: float, baseline_days: int = 10, recent_days: int = 3):
    """Build a deterministic daily_series dict: `baseline_days` days at
    `baseline_value`, followed immediately by `recent_days` days at
    `recent_value`, dated so the last day is 2026-07-21 (a fixed as_of)."""
    as_of = datetime(2026, 7, 21, tzinfo=timezone.utc)
    total = baseline_days + recent_days
    series = {}
    for i in range(total):
        day_offset = total - 1 - i  # 0 = as_of day itself
        d = (as_of - _td(day_offset)).strftime("%Y-%m-%d")
        value = baseline_value if i < baseline_days else recent_value
        series[d] = value
    return series, as_of


def _td(days):
    from datetime import timedelta
    return timedelta(days=days)


class TestAbnormalAttentionScoreMath:
    def test_known_output_flat_series_is_zero(self):
        series, as_of = _series(baseline_value=1000.0, recent_value=1000.0)
        score = _abnormal_attention_score(series, as_of=as_of)
        assert score == pytest.approx(0.0, abs=1e-9)

    def test_known_output_spike_is_positive_and_exact(self):
        series, as_of = _series(baseline_value=1000.0, recent_value=5000.0)
        score = _abnormal_attention_score(series, as_of=as_of)
        expected = math.log1p(5000.0) - math.log1p(1000.0)
        assert score == pytest.approx(expected, rel=1e-9)
        assert score > 0

    def test_known_output_dropoff_is_negative(self):
        series, as_of = _series(baseline_value=1000.0, recent_value=100.0)
        score = _abnormal_attention_score(series, as_of=as_of)
        assert score < 0

    def test_empty_series_is_nan(self):
        assert math.isnan(_abnormal_attention_score({}))
        assert math.isnan(_abnormal_attention_score(None))

    def test_insufficient_baseline_history_is_nan(self):
        # Only 5 total days -- fewer than _MIN_BASELINE_DAYS (7) once the
        # 3-day recent window is carved off.
        as_of = datetime(2026, 7, 21, tzinfo=timezone.utc)
        series = {
            "2026-07-17": 100.0, "2026-07-18": 100.0, "2026-07-19": 100.0,
            "2026-07-20": 100.0, "2026-07-21": 100.0,
        }
        assert math.isnan(_abnormal_attention_score(series, as_of=as_of))

    def test_malformed_date_keys_are_skipped_not_fatal(self):
        series, as_of = _series(baseline_value=1000.0, recent_value=1000.0)
        series["not-a-date"] = 999999.0
        score = _abnormal_attention_score(series, as_of=as_of)
        assert score == pytest.approx(0.0, abs=1e-9)


# ---------------------------------------------------------------------------
# WikipediaPageviewsSource -- HTTP fetch + parse
# ---------------------------------------------------------------------------

class TestWikipediaPageviewsSource:
    def test_successful_fetch_parses_items(self):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "items": [
                {"timestamp": "2026070100", "views": 1234},
                {"timestamp": "2026070200", "views": 5678},
            ]
        }
        with patch("data.attention_sources.requests.get", return_value=mock_resp) as mock_get:
            source = WikipediaPageviewsSource()
            series = source.fetch_daily_series("Apple Inc.", 30)
        assert series == {"2026-07-01": 1234.0, "2026-07-02": 5678.0}
        # Confirm the article title is URL-safe-encoded with underscores.
        called_url = mock_get.call_args.args[0]
        assert "Apple_Inc" in called_url

    def test_empty_symbol_returns_none_no_network_call(self):
        with patch("data.attention_sources.requests.get") as mock_get:
            source = WikipediaPageviewsSource()
            assert source.fetch_daily_series("", 30) is None
            assert source.fetch_daily_series(None, 30) is None
        mock_get.assert_not_called()

    def test_http_error_degrades_to_none(self):
        with patch("data.attention_sources.requests.get", side_effect=RuntimeError("boom")):
            source = WikipediaPageviewsSource()
            assert source.fetch_daily_series("AAPL", 30) is None

    def test_404_raise_for_status_degrades_to_none(self):
        mock_resp = MagicMock()
        mock_resp.raise_for_status.side_effect = RuntimeError("404 Not Found")
        with patch("data.attention_sources.requests.get", return_value=mock_resp):
            source = WikipediaPageviewsSource()
            assert source.fetch_daily_series("NOTAREALARTICLE", 30) is None

    def test_malformed_json_payload_degrades_to_none(self):
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {"items": [{"timestamp": None, "views": None}]}
        with patch("data.attention_sources.requests.get", return_value=mock_resp):
            source = WikipediaPageviewsSource()
            assert source.fetch_daily_series("AAPL", 30) is None


# ---------------------------------------------------------------------------
# compute_attention_score -- ticker-then-company-name fallback, pytrends
# supplementary path
# ---------------------------------------------------------------------------

class TestComputeAttentionScore:
    def test_company_title_succeeds_ticker_not_tried(self):
        mock_source = MagicMock()
        series, as_of = _series(1000.0, 1000.0)
        mock_source.fetch_daily_series.return_value = series
        with patch("settings.settings.PYTRENDS_ENABLED", False):
            score = compute_attention_score(
                "AAPL", "Apple Inc.", source=mock_source, lookback_days=30, as_of=as_of,
            )
        assert score == pytest.approx(0.0, abs=1e-9)
        mock_source.fetch_daily_series.assert_called_once_with("Apple Inc.", 30)

    def test_ticker_never_tried_after_company_name_fails(self):
        mock_source = MagicMock()
        series, as_of = _series(1000.0, 2000.0)

        def side_effect(title, lookback_days):
            return None if title == "Apple Inc." else series

        mock_source.fetch_daily_series.side_effect = side_effect
        with patch("settings.settings.PYTRENDS_ENABLED", False):
            score = compute_attention_score(
                "AAPL", "Apple Inc.", source=mock_source, lookback_days=30, as_of=as_of,
            )
        # f0767: the bare ticker is never a fallback when a company name exists.
        assert math.isnan(score)
        mock_source.fetch_daily_series.assert_called_once_with("Apple Inc.", 30)

    def test_no_data_anywhere_and_pytrends_disabled_is_nan(self):
        mock_source = MagicMock()
        mock_source.fetch_daily_series.return_value = None
        with patch("settings.settings.PYTRENDS_ENABLED", False):
            score = compute_attention_score("ZZZZ", None, source=mock_source, lookback_days=30)
        assert math.isnan(score)

    def test_pytrends_fallback_used_only_when_wikipedia_empty(self):
        mock_source = MagicMock()
        mock_source.fetch_daily_series.return_value = None
        with patch("settings.settings.PYTRENDS_ENABLED", True):
            with patch(
                "data.attention_sources._fetch_pytrends_attention_score",
                return_value=0.42,
            ) as mock_pytrends:
                score = compute_attention_score("ZZZZ", None, source=mock_source, lookback_days=30)
        assert score == pytest.approx(0.42)
        mock_pytrends.assert_called_once()

    def test_pytrends_never_called_when_wikipedia_succeeds(self):
        mock_source = MagicMock()
        series, as_of = _series(1000.0, 1000.0)
        mock_source.fetch_daily_series.return_value = series
        with patch("settings.settings.PYTRENDS_ENABLED", True):
            with patch(
                "data.attention_sources._fetch_pytrends_attention_score",
            ) as mock_pytrends:
                compute_attention_score(
                    "AAPL", None, source=mock_source, lookback_days=30, as_of=as_of,
                )
        mock_pytrends.assert_not_called()


# ---------------------------------------------------------------------------
# Optional pytrends path -- 429-tolerant, never load-bearing, never raises
# ---------------------------------------------------------------------------

class TestPytrendsOptionalPath:
    def test_import_error_degrades_to_none(self):
        # pytrends is an optional dependency (requirements-optional.txt) and
        # may genuinely not be installed -- must not raise.
        with patch.dict("sys.modules", {"pytrends": None, "pytrends.request": None}):
            result = _fetch_pytrends_attention_score("AAPL", 30)
        assert result is None

    def test_simulated_429_degrades_to_none_never_raises(self):
        mock_trendreq_cls = MagicMock(side_effect=Exception("429 Too Many Requests"))
        mock_module = MagicMock()
        mock_module.TrendReq = mock_trendreq_cls
        with patch.dict("sys.modules", {"pytrends": MagicMock(), "pytrends.request": mock_module}):
            result = _fetch_pytrends_attention_score("AAPL", 30)
        assert result is None

    def test_build_payload_429_degrades_to_none(self):
        mock_instance = MagicMock()
        mock_instance.build_payload.side_effect = Exception("429 Too Many Requests")
        mock_module = MagicMock()
        mock_module.TrendReq.return_value = mock_instance
        with patch.dict("sys.modules", {"pytrends": MagicMock(), "pytrends.request": mock_module}):
            result = _fetch_pytrends_attention_score("AAPL", 30)
        assert result is None
        # No retry: exactly one construction attempt.
        mock_module.TrendReq.assert_called_once()

    def test_empty_interest_over_time_degrades_to_none(self):
        import pandas as pd
        mock_instance = MagicMock()
        mock_instance.build_payload = MagicMock()
        mock_instance.interest_over_time.return_value = pd.DataFrame()
        mock_module = MagicMock()
        mock_module.TrendReq.return_value = mock_instance
        with patch.dict("sys.modules", {"pytrends": MagicMock(), "pytrends.request": mock_module}):
            result = _fetch_pytrends_attention_score("AAPL", 30)
        assert result is None


# ---------------------------------------------------------------------------
# compute_attention_scores_for_universe -- master gate + batch behavior
# ---------------------------------------------------------------------------

class TestComputeAttentionScoresForUniverse:
    def test_disabled_makes_zero_network_calls_and_returns_empty(self):
        with patch("settings.settings.WIKIPEDIA_ATTENTION_ENABLED", False):
            with patch("data.attention_sources.requests.get") as mock_get:
                result = compute_attention_scores_for_universe(["AAPL", "MSFT"])
        assert result == {}
        mock_get.assert_not_called()

    def test_disabled_pytrends_also_not_attempted(self):
        # Regression: the master gate must short-circuit BEFORE the optional
        # pytrends overlay is ever considered, even if PYTRENDS_ENABLED=True.
        with patch("settings.settings.WIKIPEDIA_ATTENTION_ENABLED", False):
            with patch("settings.settings.PYTRENDS_ENABLED", True):
                with patch(
                    "data.attention_sources._fetch_pytrends_attention_score",
                ) as mock_pytrends:
                    result = compute_attention_scores_for_universe(["AAPL"])
        assert result == {}
        mock_pytrends.assert_not_called()

    def test_disabled_dashboard_column_stays_nan_via_map_default(self):
        # Mirrors pipeline/production_steps.py's write-back pattern: an
        # empty scores dict means every symbol's .get(sym, NaN) call falls
        # through to NaN, exactly reproducing today's placeholder fill.
        with patch("settings.settings.WIKIPEDIA_ATTENTION_ENABLED", False):
            scores = compute_attention_scores_for_universe(["AAPL", "MSFT"])
        assert math.isnan(scores.get("AAPL", float("nan")))
        assert math.isnan(scores.get("MSFT", float("nan")))

    def test_enabled_successful_fetch_populates_dict(self):
        series, as_of = _series(1000.0, 2000.0)
        mock_resp = MagicMock()
        mock_resp.raise_for_status = MagicMock()
        mock_resp.json.return_value = {
            "items": [
                {"timestamp": d.replace("-", "") + "00", "views": v}
                for d, v in series.items()
            ]
        }
        with patch("settings.settings.WIKIPEDIA_ATTENTION_ENABLED", True):
            with patch("settings.settings.PYTRENDS_ENABLED", False):
                with patch("data.attention_sources.requests.get", return_value=mock_resp):
                    result = compute_attention_scores_for_universe(["AAPL"])
        assert "AAPL" in result
        assert not math.isnan(result["AAPL"])

    def test_one_bad_symbol_does_not_abort_batch(self):
        def raising_fetch(*args, **kwargs):
            raise RuntimeError("boom")

        with patch("settings.settings.WIKIPEDIA_ATTENTION_ENABLED", True):
            with patch("settings.settings.PYTRENDS_ENABLED", False):
                with patch(
                    "data.attention_sources.compute_attention_score",
                    side_effect=[RuntimeError("boom"), 0.5],
                ):
                    result = compute_attention_scores_for_universe(["BAD", "GOOD"])
        assert math.isnan(result["BAD"])
        assert result["GOOD"] == pytest.approx(0.5)


# ---------------------------------------------------------------------------
# Wall-clock ceiling + circuit breaker (honesty-audit fix) — mirrors
# data/sentiment_sources.py::CompositeSentimentSource's identical protection
# for the identical risk shape: a slow/unreachable host stacking its
# per-request timeout across every remaining symbol with no overall bound.
# ---------------------------------------------------------------------------

class TestWallClockCeilingAndCircuitBreaker:
    def test_settings_defaults(self):
        # Pin the real pydantic defaults so the bounds aren't a test-only
        # fiction.
        assert settings.ATTENTION_INGESTION_MAX_SECONDS_PER_CYCLE == 60.0
        assert settings.ATTENTION_CIRCUIT_BREAKER_THRESHOLD == 3

    def test_wall_clock_ceiling_degrades_remaining_symbols_to_nan(self):
        # deadline = t0 + max_seconds = 0.0 + 10.0 = 10.0.
        # Loop check #1 (AAPL): 1.0 < 10.0 -> proceed, fetch attempted.
        # Loop check #2 (MSFT): 11.0 >= 10.0 -> ceiling hit, break, degrade
        # every not-yet-processed symbol (MSFT, GOOG) to NaN.
        call_times = iter([0.0, 1.0, 11.0])
        with patch("settings.settings.WIKIPEDIA_ATTENTION_ENABLED", True):
            with patch("settings.settings.ATTENTION_INGESTION_MAX_SECONDS_PER_CYCLE", 10.0):
                with patch("data.attention_sources.time.monotonic", side_effect=call_times):
                    with patch(
                        "data.attention_sources.compute_attention_score", return_value=0.5,
                    ) as mock_compute:
                        result = compute_attention_scores_for_universe(
                            ["AAPL", "MSFT", "GOOG"]
                        )
        assert result["AAPL"] == pytest.approx(0.5)
        assert math.isnan(result["MSFT"])
        assert math.isnan(result["GOOG"])
        mock_compute.assert_called_once()  # MSFT/GOOG never even attempted

    def test_circuit_breaker_trips_after_consecutive_no_score_outcomes(self):
        with patch("settings.settings.WIKIPEDIA_ATTENTION_ENABLED", True):
            with patch("settings.settings.ATTENTION_CIRCUIT_BREAKER_THRESHOLD", 2):
                # Effectively unlimited wall-clock budget so only the breaker
                # is under test here.
                with patch(
                    "settings.settings.ATTENTION_INGESTION_MAX_SECONDS_PER_CYCLE", 999.0,
                ):
                    with patch(
                        "data.attention_sources.compute_attention_score",
                        side_effect=[float("nan"), float("nan"), 0.5],
                    ) as mock_compute:
                        result = compute_attention_scores_for_universe(["A", "B", "C"])
        assert math.isnan(result["A"])
        assert math.isnan(result["B"])
        assert math.isnan(result["C"])
        # C degrades to NaN WITHOUT ever calling compute_attention_score --
        # the breaker tripped on B's consecutive failure.
        assert mock_compute.call_count == 2

    def test_success_resets_the_consecutive_failure_counter(self):
        # An intermittently-flaky source (fail, succeed, fail, succeed) must
        # never trip the breaker -- only a genuinely CONSECUTIVE run of
        # failures should.
        with patch("settings.settings.WIKIPEDIA_ATTENTION_ENABLED", True):
            with patch("settings.settings.ATTENTION_CIRCUIT_BREAKER_THRESHOLD", 2):
                with patch(
                    "settings.settings.ATTENTION_INGESTION_MAX_SECONDS_PER_CYCLE", 999.0,
                ):
                    with patch(
                        "data.attention_sources.compute_attention_score",
                        side_effect=[float("nan"), 0.5, float("nan"), 0.7],
                    ) as mock_compute:
                        result = compute_attention_scores_for_universe(
                            ["A", "B", "C", "D"]
                        )
        assert mock_compute.call_count == 4
        assert result["D"] == pytest.approx(0.7)

    def test_exception_counts_toward_breaker_same_as_nan(self):
        with patch("settings.settings.WIKIPEDIA_ATTENTION_ENABLED", True):
            with patch("settings.settings.ATTENTION_CIRCUIT_BREAKER_THRESHOLD", 2):
                with patch(
                    "settings.settings.ATTENTION_INGESTION_MAX_SECONDS_PER_CYCLE", 999.0,
                ):
                    with patch(
                        "data.attention_sources.compute_attention_score",
                        side_effect=[RuntimeError("boom"), float("nan"), 0.5],
                    ) as mock_compute:
                        result = compute_attention_scores_for_universe(["A", "B", "C"])
        assert math.isnan(result["A"])
        assert math.isnan(result["B"])
        assert math.isnan(result["C"])
        assert mock_compute.call_count == 2  # breaker tripped before C

    def test_disabled_by_default_wall_clock_and_breaker_never_consulted(self):
        # Regression: with the master gate off, the function returns before
        # even reading the new settings -- confirms no behavior change for
        # operators who haven't opted into either feature.
        with patch("settings.settings.WIKIPEDIA_ATTENTION_ENABLED", False):
            with patch("data.attention_sources.time.monotonic") as mock_monotonic:
                result = compute_attention_scores_for_universe(["AAPL"])
        assert result == {}
        mock_monotonic.assert_not_called()


# ---------------------------------------------------------------------------
# Da/Engelberg/Gao (2011) citation sanity — module docstring
# ---------------------------------------------------------------------------

def test_module_cites_da_engelberg_gao():
    import data.attention_sources as mod
    assert "Da, Engelberg" in mod.__doc__
    assert "2011" in mod.__doc__
    assert "pytrends" in mod.__doc__.lower()
    assert "archived" in mod.__doc__.lower()


# ---------------------------------------------------------------------------
# Legal-suffix candidate + 429 throttle/backoff
# ---------------------------------------------------------------------------

class TestLegalSuffixCandidate:
    def test_medallion_financial_corp_gets_a_stripped_fallback(self):
        assert resolve_article_title("MFIN", "Medallion Financial Corp.") == [
            "Medallion Financial Corp.", "Medallion Financial",
        ]

    def test_stripped_candidate_is_last_never_before_the_full_name(self):
        got = resolve_article_title("X", "Walt Disney Co")
        assert got.index("Walt Disney Co") < got.index("Walt Disney")

    def test_single_word_remainder_is_not_added(self):
        # "Apple" is the fruit: a wrong article would be a fabricated signal.
        assert resolve_article_title("AAPL", "Apple Inc.") == ["Apple Inc."]

    def test_multiple_suffixes_and_no_suffix(self):
        assert _strip_legal_suffix("Foo Bar Co., Ltd.") == "Foo Bar"
        assert _strip_legal_suffix("Berkshire Hathaway") == "Berkshire Hathaway"
        assert resolve_article_title("B", "Berkshire Hathaway") == ["Berkshire Hathaway"]


class TestWikipedia429Backoff:
    @staticmethod
    def _resp(status, headers=None, payload=None):
        r = MagicMock()
        r.status_code = status
        r.headers = headers or {}
        if status >= 400:
            r.raise_for_status.side_effect = RuntimeError(f"HTTP {status}")
        else:
            r.raise_for_status = MagicMock()
        r.json.return_value = payload or {"items": [{"timestamp": "2026070100", "views": 10}]}
        return r

    @pytest.fixture(autouse=True)
    def _retries_on(self, monkeypatch):
        """These pin the retry mechanism, which the default now leaves off
        (a 429 opens the cooldown at once): turn it back on here."""
        from data import attention_sources as a

        monkeypatch.setattr(a, "_WIKI_MAX_429_RETRIES", 2)
        monkeypatch.setattr(a, "_WIKI_COOLDOWN_THRESHOLD", 3)

    def test_429_then_success_honors_retry_after_and_uses_timeout(self):
        seq = [self._resp(429, {"Retry-After": "7"}), self._resp(200)]
        with patch("data.attention_sources.requests.get", side_effect=seq) as get, \
             patch("data.attention_sources.time.sleep") as sleep:
            series = WikipediaPageviewsSource().fetch_daily_series("Medallion Financial", 30)
        assert series == {"2026-07-01": 10.0}
        assert get.call_count == 2
        assert all(c.kwargs.get("timeout") for c in get.call_args_list)
        assert 7.0 in [c.args[0] for c in sleep.call_args_list]

    def test_persistent_429_is_bounded_and_degrades_to_none(self):
        from data import attention_sources as a

        with patch("data.attention_sources.requests.get",
                   return_value=self._resp(429, {"Retry-After": "9999"})) as get, \
             patch("data.attention_sources.time.sleep") as sleep:
            assert WikipediaPageviewsSource().fetch_daily_series("AAPL", 30) is None
        assert get.call_count == a._WIKI_MAX_429_RETRIES + 1
        waits = [c.args[0] for c in sleep.call_args_list]
        assert max(waits) <= a._WIKI_MAX_RETRY_WAIT_SECONDS

    def test_default_first_429_opens_cooldown_without_sleeping(self, monkeypatch):
        """Review 2026-11-23: inline Retry-After sleeps (18-30 s) stalled the
        strategy step. By default a 429 is not retried; it opens the cooldown,
        so the next article makes no request at all."""
        from data import attention_sources as a

        monkeypatch.setattr(a, "_WIKI_MAX_429_RETRIES", 0)
        monkeypatch.setattr(a, "_WIKI_COOLDOWN_THRESHOLD", 1)
        src = WikipediaPageviewsSource()
        with patch("data.attention_sources.requests.get",
                   return_value=self._resp(429, {"Retry-After": "30"})) as get, \
             patch("data.attention_sources.time.sleep") as sleep:
            assert src.fetch_daily_series("First Co", 30) is None
            assert src.fetch_daily_series("Second Co", 30) is None
        assert get.call_count == 1
        assert sleep.call_count == 0

    def test_unparseable_retry_after_falls_back_to_backoff(self):
        from data import attention_sources as a

        assert a._wiki_retry_wait(self._resp(429, {"Retry-After": "soon"}), 1) == \
            a._WIKI_DEFAULT_429_BACKOFF_SECONDS * 2

    def test_non_429_error_is_not_retried(self):
        with patch("data.attention_sources.requests.get",
                   return_value=self._resp(404)) as get, \
             patch("data.attention_sources.time.sleep"):
            assert WikipediaPageviewsSource().fetch_daily_series("NOPE", 30) is None
        assert get.call_count == 1


class TestWikipediaDailyCacheDeadlineCooldown:
    _resp = staticmethod(TestWikipedia429Backoff._resp)

    def test_same_day_second_call_makes_no_http_and_new_day_refetches(self):
        from data import attention_sources as a
        from datetime import date

        src = WikipediaPageviewsSource()
        with patch("data.attention_sources.requests.get", return_value=self._resp(200)) as get:
            first = src.fetch_daily_series("Apple Inc.", 30)
            second = src.fetch_daily_series("Apple Inc.", 30)
            assert first == second and first is not None
            assert get.call_count == 1
            src.fetch_daily_series("Apple Inc.", 60)  # different lookback -> own key
            assert get.call_count == 2
            with patch("data.attention_sources._wiki_today", return_value=date(2099, 1, 1)):
                src.fetch_daily_series("Apple Inc.", 30)
            assert get.call_count == 3
        assert all(k[0] != "x" for k in a._wiki_series_cache)

    def test_entry_older_than_max_age_refetches(self):
        """A same-day entry past _WIKI_CACHE_MAX_AGE_SECONDS is refetched (a
        fetch just after UTC midnight can predate the closed day's bucket)."""
        src = WikipediaPageviewsSource()
        with patch("data.attention_sources.requests.get", return_value=self._resp(200)) as get:
            src.fetch_daily_series("Apple Inc.", 30)
            with patch("data.attention_sources._WIKI_CACHE_MAX_AGE_SECONDS", 0.0):
                src.fetch_daily_series("Apple Inc.", 30)
            assert get.call_count == 2

    def test_failures_are_not_cached(self):
        # A 404 (missing article) IS remembered for the UTC day -- see
        # tests/test_news_attention_bottlenecks_2026_11_24.py. Any other
        # failure is retried on the next call.
        src = WikipediaPageviewsSource()
        with patch("data.attention_sources.requests.get", return_value=self._resp(500)) as get:
            assert src.fetch_daily_series("NOPE", 30) is None
            assert src.fetch_daily_series("NOPE", 30) is None
        assert get.call_count == 2

    def test_429_wait_past_deadline_is_not_retried(self):
        with patch("data.attention_sources.requests.get",
                   return_value=self._resp(429, {"Retry-After": "20"})) as get, \
             patch("data.attention_sources.time.sleep") as sleep:
            import time as _t
            out = WikipediaPageviewsSource().fetch_daily_series(
                "AAPL", 30, deadline=_t.monotonic() + 5.0,
            )
        assert out is None
        assert get.call_count == 1
        assert 20.0 not in [c.args[0] for c in sleep.call_args_list]

    def test_compute_attention_score_checks_deadline_between_titles(self):
        mock_source = MagicMock()
        mock_source.fetch_daily_series.return_value = None
        import time as _t
        score = compute_attention_score(
            "AAPL", "Apple Inc.", source=mock_source, lookback_days=30,
            deadline=_t.monotonic() - 1.0,
        )
        assert math.isnan(score)
        mock_source.fetch_daily_series.assert_not_called()

    def test_deadline_only_passed_when_given(self):
        mock_source = MagicMock()
        mock_source.fetch_daily_series.return_value = None
        compute_attention_score("AAPL", source=mock_source, lookback_days=30)
        mock_source.fetch_daily_series.assert_called_once_with("AAPL", 30)

    def test_cooldown_opens_after_three_429s_and_skips_requests(self):
        src = WikipediaPageviewsSource()
        with patch("data.attention_sources.requests.get", return_value=self._resp(429)) as get, \
             patch("data.attention_sources.time.sleep"):
            for t in ("A1", "B1", "C1"):
                assert src.fetch_daily_series(t, 30) is None
            n = get.call_count
            assert src.fetch_daily_series("D1", 30) is None
            assert get.call_count == n

    def test_non_429_resets_consecutive_counter(self, monkeypatch):
        from data import attention_sources as a

        monkeypatch.setattr(a, "_WIKI_MAX_429_RETRIES", 2)
        monkeypatch.setattr(a, "_WIKI_COOLDOWN_THRESHOLD", 3)
        src = WikipediaPageviewsSource()
        seq = ([self._resp(429)] * 3 + [self._resp(404)] + [self._resp(429)] * 6)
        with patch("data.attention_sources.requests.get", side_effect=seq) as get, \
             patch("data.attention_sources.time.sleep"):
            src.fetch_daily_series("A2", 30)   # 1 consecutive (3 reqs w/ retries)
            src.fetch_daily_series("B2", 30)   # 404 -> reset
            assert get.call_count == 4
            src.fetch_daily_series("C2", 30)
            src.fetch_daily_series("D2", 30)
            assert get.call_count == 10  # no cooldown yet (only 2 consecutive)


# ---------------------------------------------------------------------------
# Bug sweep 2026-11 (data layer), group C: P1 / P10
# ---------------------------------------------------------------------------


def test_get_attention_source_concurrent_first_access_builds_one_instance(monkeypatch):
    """Regression (P1): the check-then-set singleton was unlocked, so racing
    first callers each built a WikipediaPageviewsSource and kept only the last."""
    import threading
    import time

    import data.attention_sources as attn

    built = []

    class _SlowSource:
        def __init__(self):
            built.append(self)
            time.sleep(0.05)  # widen the window between the check and the set

    attn.reset_attention_source()
    monkeypatch.setattr(attn, "WikipediaPageviewsSource", _SlowSource)
    n = 8
    barrier = threading.Barrier(n)
    got = []

    def _worker():
        barrier.wait()
        got.append(attn.get_attention_source())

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
        attn.reset_attention_source()


class TestPytrendsOverlaySharesGoogleTrendsBudget:
    """Regression (P10): the overlay built its own TrendReq and called it with
    no request spacing, and its failures never reached
    data.google_trends_client's failure counter, so the two Trends consumers
    did not share one budget or one cooldown."""

    @pytest.fixture(autouse=True)
    def _fresh_trends_state(self):
        from data import google_trends_client
        google_trends_client.reset_limiter_state()
        yield
        google_trends_client.reset_limiter_state()

    @staticmethod
    def _module(build_payload_exc=None):
        import pandas as pd
        instance = MagicMock()
        if build_payload_exc is not None:
            instance.build_payload.side_effect = build_payload_exc
        instance.interest_over_time.return_value = pd.DataFrame({"AAPL": [10.0, 20.0, 30.0]})
        module = MagicMock()
        module.TrendReq.return_value = instance
        return module

    def test_overlay_request_waits_on_the_shared_spacing(self, monkeypatch):
        from data import google_trends_client
        calls = []
        real = google_trends_client.wait_for_request_slot if hasattr(
            google_trends_client, "wait_for_request_slot") else None
        assert real is not None, "google_trends_client exposes no shared request-slot function"

        def _spy(*a, **k):
            calls.append((a, k))
            return True

        monkeypatch.setattr(google_trends_client, "wait_for_request_slot", _spy)
        with patch.dict("sys.modules", {"pytrends": MagicMock(), "pytrends.request": self._module()}):
            assert _fetch_pytrends_attention_score("AAPL", 90) is not None
        assert len(calls) == 1

    def test_overlay_spacing_honours_the_trends_min_interval(self, monkeypatch):
        """A second overlay request right after a Trends request must wait
        GOOGLE_TRENDS_MIN_REQUEST_INTERVAL_SECONDS (here: skip, because the
        wait would cross the caller's deadline)."""
        import time as _time

        from data import google_trends_client
        monkeypatch.setattr(settings, "GOOGLE_TRENDS_MIN_REQUEST_INTERVAL_SECONDS", 60.0)
        monkeypatch.setattr(google_trends_client, "_last_request_time", _time.monotonic())
        module = self._module()
        with patch.dict("sys.modules", {"pytrends": MagicMock(), "pytrends.request": module}):
            result = _fetch_pytrends_attention_score(
                "AAPL", 90, deadline=_time.monotonic() + 1.0,
            )
        assert result is None
        module.TrendReq.assert_not_called()

    def test_overlay_failures_feed_the_shared_failure_counter(self, monkeypatch):
        from data import google_trends_client
        monkeypatch.setattr(settings, "GOOGLE_TRENDS_MIN_REQUEST_INTERVAL_SECONDS", 0.0)
        monkeypatch.setattr(settings, "GOOGLE_TRENDS_COOLDOWN_THRESHOLD", 2)
        module = self._module(build_payload_exc=Exception("429 Too Many Requests"))
        with patch.dict("sys.modules", {"pytrends": MagicMock(), "pytrends.request": module}):
            _fetch_pytrends_attention_score("AAPL", 90)
            _fetch_pytrends_attention_score("MSFT", 90)
        assert google_trends_client._consecutive_failures == 2
        assert google_trends_client.is_in_cooldown()
