"""Tests for data/sentiment_source_class.py -- the pure news-vs-comment
source taxonomy shared by Sector Selection's Sector Heat Factor and the
composite sentiment index S_t."""
from __future__ import annotations

from unittest.mock import patch

import pytest

from data.sentiment_source_class import classify_source


class TestClassifySource:
    """Same-shape ``classify_source(x) == y`` checks are parametrized; the ids
    keep the old function names greppable (test_default_comment_sources,
    test_default_news_sources, test_finnhub_is_news_even_though_excluded_from_default_fanout,
    test_google_news_is_news, test_case_insensitive, test_whitespace_stripped,
    test_empty_string_is_unknown, test_none_like_falsy_is_unknown,
    test_unrecognized_source_is_unknown_not_news,
    test_stocktwits_pre_classified_as_comment_even_though_source_absent,
    test_custom_comment_sources_setting_respected,
    test_reddit_removed_from_comment_sources_falls_through_to_unknown,
    test_comment_source_with_no_other_classification_falls_through_to_unknown,
    test_empty_comment_sources_setting_reddit_is_unknown). Tests that made
    several assertions are one case per assertion. Every input and expected
    class is unchanged."""

    @pytest.mark.parametrize(
        "source, expected",
        [
            pytest.param("reddit", "comment", id="default_comment_sources"),
            pytest.param("gdelt", "news", id="default_news_sources-gdelt"),
            pytest.param("yahoo_rss", "news", id="default_news_sources-yahoo_rss"),
            pytest.param("edgar", "news", id="default_news_sources-edgar"),
            # 'finnhub' is a legitimate news source in the vocabulary even
            # though it's excluded from SENTIMENT_SOURCES' default (NewsCatalyst
            # already fetches it directly) -- an operator who adds it back must
            # not have it silently misclassified.
            pytest.param("finnhub", "news", id="finnhub_is_news_even_though_excluded_from_default_fanout"),
            pytest.param("google_news", "news", id="google_news_is_news"),
            pytest.param("REDDIT", "comment", id="case_insensitive-REDDIT"),
            pytest.param("GDELT", "news", id="case_insensitive-GDELT"),
            pytest.param("  reddit  ", "comment", id="whitespace_stripped"),
            pytest.param("", "unknown", id="empty_string_is_unknown"),
            pytest.param(None, "unknown", id="none_like_falsy_is_unknown"),
            # An unclassified source must never default to news -- that would
            # silently inflate the news volume term for a source nobody vetted.
            pytest.param("some_future_platform", "unknown", id="unrecognized_source_is_unknown_not_news"),
            # SENTIMENT_COMMENT_SOURCES lists 'stocktwits' ahead of
            # data/sentiment_sources.py actually implementing it (Sentiment
            # Source Class Phase 4) -- classify_source must already route it to
            # 'comment' the moment ingestion exists, with zero code change here.
            pytest.param("stocktwits", "comment",
                         id="stocktwits_pre_classified_as_comment_even_though_source_absent"),
        ],
    )
    def test_default_classification(self, source, expected):
        assert classify_source(source) == expected

    @pytest.mark.parametrize(
        "comment_sources, source, expected",
        [
            pytest.param("reddit,discord", "discord", "comment",
                         id="custom_comment_sources_setting_respected"),
            # The Reddit source was removed 2026-09, so 'reddit' is no longer in
            # the default SENTIMENT_SOURCES fan-out; once it's carved out of
            # SENTIMENT_COMMENT_SOURCES a historical 'reddit' audit row is
            # genuinely unclassified -- 'unknown', never silently 'news'.
            pytest.param("discord", "reddit", "unknown",
                         id="reddit_removed_from_comment_sources_falls_through_to_unknown"),
            # A name that's ONLY ever recognized via SENTIMENT_COMMENT_SOURCES
            # (not a member of SENTIMENT_SOURCES or the known-news vocabulary),
            # once removed from that setting, must become genuinely 'unknown' --
            # never silently 'news' for a source nobody classified as such.
            pytest.param("reddit", "stocktwits", "unknown",
                         id="comment_source_with_no_other_classification_falls_through_to_unknown"),
            pytest.param("", "reddit", "unknown", id="empty_comment_sources_setting_reddit_is_unknown"),
            pytest.param("", "stocktwits", "unknown", id="empty_comment_sources_setting_stocktwits_is_unknown"),
        ],
    )
    def test_classification_with_comment_sources_setting(self, comment_sources, source, expected):
        with patch("settings.settings.SENTIMENT_COMMENT_SOURCES", comment_sources):
            assert classify_source(source) == expected
