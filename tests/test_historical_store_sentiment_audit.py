"""Tests for data/historical_store.py's sentiment_ingestion_audit table
(Sentiment Pipeline Phase 2) -- per-document audit trail, DDL wiring,
the trading-day roll (leakage-critical), and the write path.

Mirrors tests/test_historical_store_news_history.py's coverage shape.
"""
from __future__ import annotations

import itertools
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

import pytest

from data.historical_store import HistoricalStore

# Each generated doc is a DISTINCT document (unique text): the audit table now
# dedups identical (source, symbol, as_of, text) rows across cycles, so tests
# that seed N documents must not seed N copies of one.
_DOC_SEQ = itertools.count()


class TestSentimentAuditDDL:
    @pytest.mark.parametrize(
        "table",
        [
            pytest.param("sentiment_ingestion_audit", id="TestSentimentAuditDDL"),
            pytest.param("sentiment_llm_verification_cache", id="TestSentimentLLMVerificationCache"),
            pytest.param("rag_indexed_docs", id="TestRagIndexedDocs"),
        ],
    )
    def test_table_created_on_init(self, tmp_path, table):
        """Constructing a HistoricalStore creates each sentiment table. The three
        cases replace the identical ``test_table_created_on_init`` that used to
        live in each of TestSentimentAuditDDL, TestSentimentLLMVerificationCache
        and TestRagIndexedDocs (the case id is the class it came from)."""
        db = str(tmp_path / "sentiment.db")
        HistoricalStore(db_path=db)
        with closing(sqlite3.connect(db)) as conn, conn:
            row = conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' "
                "AND name=?",
                (table,),
            ).fetchone()
        assert row is not None

    def test_ensure_tables_idempotent(self, tmp_path):
        """Constructing a second HistoricalStore against the same DB must not raise."""
        db = str(tmp_path / "sentiment.db")
        HistoricalStore(db_path=db)
        HistoricalStore(db_path=db)  # should not raise

    def test_no_foreign_key_on_symbol(self, tmp_path):
        """C2 fix: symbol is a free-text dimension, no FK to account_positions."""
        db = str(tmp_path / "sentiment.db")
        HistoricalStore(db_path=db)
        with closing(sqlite3.connect(db)) as conn, conn:
            fks = conn.execute("PRAGMA foreign_key_list(sentiment_ingestion_audit)").fetchall()
        assert fks == []


class TestResolveTradingDay:
    """One parametrized test; the ids are the old function names minus ``test_``
    (test_intraday_timestamp_same_day, test_post_close_rolls_to_next_day,
    test_exactly_at_close_rolls_to_next_day, test_just_before_close_stays_same_day,
    test_friday_post_close_rolls_to_monday, test_saturday_timestamp_rolls_to_monday,
    test_naive_datetime_assumed_utc, test_winter_est_offset_handled). Same
    timestamps and expected days as before; the per-case comments are the old
    inline ones."""

    @pytest.mark.parametrize(
        "as_of, expected",
        [
            # 10:00 AM ET on a Tuesday -- well before close, same trading day.
            # 10:00 ET (EDT, UTC-4)
            pytest.param(datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc), "2026-07-21",
                         id="intraday_timestamp_same_day"),
            # 16:01 ET must roll to t+1, not stay on t -- the leakage-critical rule.
            # 16:01 ET (EDT)
            pytest.param(datetime(2026, 7, 21, 20, 1, tzinfo=timezone.utc), "2026-07-22",
                         id="post_close_rolls_to_next_day"),
            # 16:00 ET exactly is treated as post-close (>=), not pre-close.
            # 16:00 ET (EDT)
            pytest.param(datetime(2026, 7, 21, 20, 0, tzinfo=timezone.utc), "2026-07-22",
                         id="exactly_at_close_rolls_to_next_day"),
            # 15:59 ET (EDT)
            pytest.param(datetime(2026, 7, 21, 19, 59, tzinfo=timezone.utc), "2026-07-21",
                         id="just_before_close_stays_same_day"),
            # 2026-07-24 is a Friday. Post-close Friday must roll over the weekend.
            # Fri 16:01 ET -> Monday
            pytest.param(datetime(2026, 7, 24, 20, 1, tzinfo=timezone.utc), "2026-07-27",
                         id="friday_post_close_rolls_to_monday"),
            # Saturday -> Monday
            pytest.param(datetime(2026, 7, 25, 12, 0, tzinfo=timezone.utc), "2026-07-27",
                         id="saturday_timestamp_rolls_to_monday"),
            # naive, no tzinfo -> assumed UTC
            pytest.param(datetime(2026, 7, 21, 14, 0), "2026-07-21",
                         id="naive_datetime_assumed_utc"),
            # January -- EST (UTC-5), not EDT. 16:01 ET = 21:01 UTC.
            # 16:01 EST
            pytest.param(datetime(2026, 1, 21, 21, 1, tzinfo=timezone.utc), "2026-01-22",
                         id="winter_est_offset_handled"),
        ],
    )
    def test_resolve_trading_day(self, as_of, expected):
        assert HistoricalStore.resolve_trading_day(as_of) == expected


class TestSaveSentimentDocuments:
    def _base_doc(self, **overrides):
        doc = {
            "as_of": datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc),  # 10:00 ET
            "symbol": "aapl",
            "source_name": "finnhub",
            "text_content": "Apple beats earnings expectations",
            "raw_sentiment_score": 0.6,
        }
        doc.update(overrides)
        return doc

    def test_round_trip_minimal_fields(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([self._base_doc()])

        with closing(sqlite3.connect(db)) as conn, conn:
            row = conn.execute(
                "SELECT symbol, source_name, trading_day, raw_sentiment_score, "
                "s_authority, credibility_weight, is_bot, final_weighted_score "
                "FROM sentiment_ingestion_audit"
            ).fetchone()
        assert row[0] == "AAPL"  # uppercased
        assert row[1] == "finnhub"
        assert row[2] == "2026-07-21"
        assert row[3] == pytest.approx(0.6)
        assert row[4] is None  # s_authority not supplied -> NULL, never fabricated
        assert row[5] is None  # credibility_weight not supplied -> NULL
        assert row[6] == 0  # is_bot defaults to 0
        assert row[7] == pytest.approx(0.6)  # defaults to raw_sentiment_score

    def test_full_credibility_fields_persisted(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([self._base_doc(
            author_handle="some_user",
            s_authority=0.8, s_humanity=0.9, s_verification=0.7,
            credibility_weight=0.75, is_bot=1,
            final_weighted_score=0.45,
        )])

        with closing(sqlite3.connect(db)) as conn, conn:
            row = conn.execute(
                "SELECT author_handle, s_authority, s_humanity, s_verification, "
                "credibility_weight, is_bot, final_weighted_score "
                "FROM sentiment_ingestion_audit"
            ).fetchone()
        assert row == ("some_user", pytest.approx(0.8), pytest.approx(0.9),
                        pytest.approx(0.7), pytest.approx(0.75), 1, pytest.approx(0.45))

    def test_multiple_documents_batch_insert(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([
            self._base_doc(symbol="AAPL"),
            self._base_doc(symbol="MSFT", raw_sentiment_score=-0.3),
        ])
        with closing(sqlite3.connect(db)) as conn, conn:
            count = conn.execute("SELECT COUNT(*) FROM sentiment_ingestion_audit").fetchone()[0]
        assert count == 2

    def test_empty_documents_is_a_noop(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([])  # must not raise

        with closing(sqlite3.connect(db)) as conn, conn:
            count = conn.execute("SELECT COUNT(*) FROM sentiment_ingestion_audit").fetchone()[0]
        assert count == 0

    def test_write_failure_is_swallowed(self, tmp_path, monkeypatch):
        """CONSTRAINT #6: a write failure must never raise out of this method."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated DB failure")

        monkeypatch.setattr(store, "_now_utc_iso", _boom)

        store.save_sentiment_documents([self._base_doc()])  # must not raise

    def test_post_close_document_lands_on_next_trading_day(self, tmp_path):
        """End-to-end: a document ingested after close is archived under t+1,
        not t -- the leakage-critical guarantee this table exists to provide."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([self._base_doc(
            as_of=datetime(2026, 7, 21, 20, 1, tzinfo=timezone.utc),  # 16:01 ET
        )])

        with closing(sqlite3.connect(db)) as conn, conn:
            trading_day = conn.execute(
                "SELECT trading_day FROM sentiment_ingestion_audit"
            ).fetchone()[0]
        assert trading_day == "2026-07-22"


class TestGetSentimentAggregateBySymbol:
    """Sentiment Pipeline Phase 4 -- per-symbol read aggregation."""

    def _seed(self, store, rows):
        store.save_sentiment_documents(rows)

    def _doc(self, **overrides):
        base = dict(
            as_of=datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc),  # 10:00 ET
            symbol="AAPL",
            source_name="finnhub",
            text_content=f"test {next(_DOC_SEQ)}",
            raw_sentiment_score=0.5,
        )
        base.update(overrides)
        return base

    def test_no_rows_returns_empty_dict(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        assert store.get_sentiment_aggregate_by_symbol("2026-07-21") == {}

    def test_aggregates_mean_final_weighted_score(self, tmp_path):
        """Finding 5 fix: ``credibility_weighted_sentiment`` is a genuine
        credibility-WEIGHTED mean (``sum(final_weighted_score) /
        sum(credibility_weight)``), not a plain per-document mean -- see
        tests/test_historical_store_sentiment_aggregate.py for the full
        weighted-vs-naive-mean coverage. Both documents here carry an EQUAL
        credibility_weight, so the weighted mean coincides with the plain
        mean (0.6), exercising the equal-weight degenerate case without
        duplicating the dedicated unequal-weight tests."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        self._seed(store, [
            self._doc(final_weighted_score=0.4, credibility_weight=1.0),
            self._doc(final_weighted_score=0.8, credibility_weight=1.0),
        ])
        result = store.get_sentiment_aggregate_by_symbol("2026-07-21")
        assert result["AAPL"]["credibility_weighted_sentiment"] == pytest.approx(0.6)

    def test_aggregates_bot_activity_ratio(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        self._seed(store, [
            self._doc(is_bot=1),
            self._doc(is_bot=0),
            self._doc(is_bot=0),
            self._doc(is_bot=0),
        ])
        result = store.get_sentiment_aggregate_by_symbol("2026-07-21")
        assert result["AAPL"]["bot_activity_ratio"] == pytest.approx(0.25)

    def test_aggregates_source_credibility(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        self._seed(store, [
            self._doc(credibility_weight=0.5),
            self._doc(credibility_weight=1.0),
        ])
        result = store.get_sentiment_aggregate_by_symbol("2026-07-21")
        assert result["AAPL"]["aggregated_source_credibility"] == pytest.approx(0.75)

    def test_null_credibility_weight_yields_nan_not_crash(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        self._seed(store, [self._doc()])  # credibility_weight defaults to None/NULL
        result = store.get_sentiment_aggregate_by_symbol("2026-07-21")
        import math
        assert math.isnan(result["AAPL"]["aggregated_source_credibility"])

    def test_separate_symbols_aggregated_independently(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        self._seed(store, [
            self._doc(symbol="AAPL", final_weighted_score=0.9, credibility_weight=1.0),
            self._doc(symbol="MSFT", final_weighted_score=-0.2, credibility_weight=1.0),
        ])
        result = store.get_sentiment_aggregate_by_symbol("2026-07-21")
        assert set(result.keys()) == {"AAPL", "MSFT"}
        assert result["AAPL"]["credibility_weighted_sentiment"] == pytest.approx(0.9)
        assert result["MSFT"]["credibility_weighted_sentiment"] == pytest.approx(-0.2)

    def test_scoped_strictly_to_trading_day_no_leakage(self, tmp_path):
        """Leakage-critical: a document whose as_of rolled to t+1 at write
        time must be invisible to a read for trading day t."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        self._seed(store, [
            self._doc(final_weighted_score=0.9, credibility_weight=1.0),  # trading_day 2026-07-21
            self._doc(
                as_of=datetime(2026, 7, 21, 20, 1, tzinfo=timezone.utc),  # 16:01 ET -> rolls to 07-22
                final_weighted_score=-0.9, credibility_weight=1.0,
            ),
        ])
        today_result = store.get_sentiment_aggregate_by_symbol("2026-07-21")
        tomorrow_result = store.get_sentiment_aggregate_by_symbol("2026-07-22")
        assert today_result["AAPL"]["credibility_weighted_sentiment"] == pytest.approx(0.9)
        assert tomorrow_result["AAPL"]["credibility_weighted_sentiment"] == pytest.approx(-0.9)

    def test_read_failure_returns_empty_dict(self, tmp_path, monkeypatch):
        """CONSTRAINT #6: a read failure must never raise."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated DB failure")

        monkeypatch.setattr(store, "Session", _boom)
        result = store.get_sentiment_aggregate_by_symbol("2026-07-21")  # must not raise
        assert result == {}


class TestGetSentimentDailyBySourceClass:
    """Sentiment Source Class Phase 0 (Sector Selection / BERT-LLA
    integration) -- per-(symbol, trading_day) news vs. comment aggregation,
    the shared substrate for Sector Heat Factor's news+review volume terms
    and the composite sentiment index S_t."""

    def _doc(self, **overrides):
        base = dict(
            as_of=datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc),  # 10:00 ET
            symbol="AAPL",
            source_name="finnhub",
            text_content=f"test {next(_DOC_SEQ)}",
            raw_sentiment_score=0.5,
        )
        base.update(overrides)
        return base

    def test_empty_symbols_returns_empty_dict(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        assert store.get_sentiment_daily_by_source_class([], "2026-07-21", "2026-07-21") == {}

    def test_no_rows_returns_empty_dict(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        result = store.get_sentiment_daily_by_source_class(
            ["AAPL"], "2026-07-21", "2026-07-21"
        )
        assert result == {}

    def test_news_only_day_yields_zero_comment_count_not_nan_count(self, tmp_path):
        """A day WITH ingestion but no comment-source rows gets a genuine
        zero comment count (we looked and saw nothing), while the comment
        MEAN SCORE stays NaN (there is no score to average over zero rows)."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([
            self._doc(source_name="gdelt", final_weighted_score=0.4),
            self._doc(source_name="yahoo_rss", final_weighted_score=0.8),
        ])
        result = store.get_sentiment_daily_by_source_class(
            ["AAPL"], "2026-07-21", "2026-07-21"
        )
        day = result["AAPL"]["2026-07-21"]
        assert day["news_count"] == pytest.approx(2.0)
        assert day["news_mean_score"] == pytest.approx(0.6)
        assert day["comment_count"] == pytest.approx(0.0)
        import math
        assert math.isnan(day["comment_mean_score"])

    def test_universe_above_sqlite_variable_limit_is_chunked(self, tmp_path, monkeypatch):
        """The symbol filter used to be one unchunked ``IN (?, ...)``: above
        SQLite's bound-variable limit the query raised, was caught, and the
        method returned ``{}`` -- indistinguishable from "no coverage". The
        connection's limit is lowered to 999 (the old SQLite default) so the
        test is deterministic whatever the local SQLite build allows."""
        import db_config

        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([
            self._doc(symbol="AAPL", source_name="reddit", final_weighted_score=0.5),
            self._doc(symbol="ZZZZ", source_name="gdelt", final_weighted_score=0.3),
        ])
        real_get = db_config.get_dbapi_connection

        def _limited(raw):
            conn = real_get(raw)
            conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
            return conn

        monkeypatch.setattr(db_config, "get_dbapi_connection", _limited)
        symbols = ["AAPL"] + [f"S{i:05d}" for i in range(1500)] + ["ZZZZ"]
        result = store.get_sentiment_daily_by_source_class(
            symbols, "2026-07-21", "2026-07-21"
        )
        assert set(result) == {"AAPL", "ZZZZ"}
        assert result["AAPL"]["2026-07-21"]["comment_count"] == pytest.approx(1.0)
        assert result["ZZZZ"]["2026-07-21"]["news_count"] == pytest.approx(1.0)

    def test_comment_only_day_yields_zero_news_count(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([
            self._doc(source_name="reddit", final_weighted_score=-0.2),
        ])
        result = store.get_sentiment_daily_by_source_class(
            ["AAPL"], "2026-07-21", "2026-07-21"
        )
        day = result["AAPL"]["2026-07-21"]
        assert day["comment_count"] == pytest.approx(1.0)
        assert day["comment_mean_score"] == pytest.approx(-0.2)
        assert day["news_count"] == pytest.approx(0.0)

    def test_day_never_ingested_is_absent_not_zero(self, tmp_path):
        """CONSTRAINT #4: a trading_day with NO rows at all (ingestion never
        ran, or ran and found nothing off-window) must not appear in the
        result at all -- callers must not coerce a missing key to zero."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([self._doc()])  # 2026-07-21 only
        result = store.get_sentiment_daily_by_source_class(
            ["AAPL"], "2026-07-01", "2026-07-31"
        )
        assert "2026-07-20" not in result["AAPL"]
        assert "2026-07-22" not in result["AAPL"]
        assert "2026-07-21" in result["AAPL"]

    def test_unknown_source_excluded_from_both_buckets(self, tmp_path):
        """A source_name recognized by neither list must not silently
        inflate either the news or comment volume term."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([
            self._doc(source_name="some_future_unclassified_source"),
        ])
        result = store.get_sentiment_daily_by_source_class(
            ["AAPL"], "2026-07-21", "2026-07-21"
        )
        assert result == {}

    def test_symbols_filtered_independently(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([
            self._doc(symbol="AAPL", source_name="reddit", final_weighted_score=0.5),
            self._doc(symbol="MSFT", source_name="reddit", final_weighted_score=-0.5),
        ])
        result = store.get_sentiment_daily_by_source_class(
            ["AAPL"], "2026-07-21", "2026-07-21"
        )
        assert set(result.keys()) == {"AAPL"}

    def test_date_range_scoped_correctly(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([
            self._doc(as_of=datetime(2026, 6, 1, 14, 0, tzinfo=timezone.utc)),
            self._doc(as_of=datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc)),
        ])
        result = store.get_sentiment_daily_by_source_class(
            ["AAPL"], "2026-07-01", "2026-07-31"
        )
        assert list(result["AAPL"].keys()) == ["2026-07-21"]

    def test_read_failure_returns_empty_dict(self, tmp_path, monkeypatch):
        """CONSTRAINT #6: a read failure must never raise."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated DB failure")

        monkeypatch.setattr(store, "Session", _boom)
        result = store.get_sentiment_daily_by_source_class(
            ["AAPL"], "2026-07-21", "2026-07-21"
        )
        assert result == {}


class TestGetSentimentArchiveDepthBySource:
    """Per-source depth tracking -- lets a future validation gate check
    institutional (GDELT/EDGAR/Finnhub) depth separately from social
    (Reddit/Yahoo RSS) depth instead of one blended number."""

    def _doc(self, **overrides):
        base = dict(
            as_of=datetime(2026, 7, 1, 14, 0, tzinfo=timezone.utc),
            symbol="AAPL",
            source_name="gdelt",
            text_content=f"test {next(_DOC_SEQ)}",
            raw_sentiment_score=0.5,
        )
        base.update(overrides)
        return base

    def test_empty_table_returns_empty_dict(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        assert store.get_sentiment_archive_depth_by_source() == {}

    def test_grouped_by_source_independently(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([
            self._doc(source_name="gdelt", as_of=datetime(2026, 2, 1, tzinfo=timezone.utc)),
            self._doc(source_name="gdelt", as_of=datetime(2026, 6, 1, tzinfo=timezone.utc)),
            self._doc(source_name="reddit", as_of=datetime(2026, 7, 10, tzinfo=timezone.utc)),
        ])
        result = store.get_sentiment_archive_depth_by_source()
        assert set(result.keys()) == {"gdelt", "reddit"}
        assert result["gdelt"]["document_count"] == 2
        assert result["reddit"]["document_count"] == 1

    def test_depth_days_reflects_earliest_document(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        earliest = datetime.now(timezone.utc) - timedelta(days=150)
        store.save_sentiment_documents([
            self._doc(source_name="gdelt", as_of=earliest),
            self._doc(source_name="gdelt", as_of=datetime.now(timezone.utc) - timedelta(days=1)),
        ])
        result = store.get_sentiment_archive_depth_by_source()
        # ~150 days deep, not the more-recent document's age.
        assert 148 <= result["gdelt"]["depth_days"] <= 151

    def test_institutional_and_social_depth_tracked_independently(self, tmp_path):
        """The whole point: a shallow social source must not be masked by a
        deep institutional one, or vice versa."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([
            self._doc(source_name="gdelt", as_of=datetime.now(timezone.utc) - timedelta(days=160)),
            self._doc(source_name="reddit", as_of=datetime.now(timezone.utc) - timedelta(days=3)),
        ])
        result = store.get_sentiment_archive_depth_by_source()
        assert result["gdelt"]["depth_days"] > 150
        assert result["reddit"]["depth_days"] < 10

    def test_read_failure_returns_empty_dict(self, tmp_path, monkeypatch):
        """CONSTRAINT #6: a read failure must never raise."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated DB failure")

        monkeypatch.setattr(store, "Session", _boom)
        result = store.get_sentiment_archive_depth_by_source()  # must not raise
        assert result == {}


class TestVerificationMethodColumn:
    """Sentiment Pipeline Phase 2 PR2 -- AI-Assisted Credibility Filtering.
    ``sentiment_ingestion_audit.verification_method`` records which method
    actually produced a row's ``s_verification`` value."""

    def _base_doc(self, **overrides):
        doc = {
            "as_of": datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc),
            "symbol": "aapl",
            "source_name": "reddit",
            "text_content": "Apple beats earnings expectations",
            "raw_sentiment_score": 0.6,
        }
        doc.update(overrides)
        return doc

    def test_column_created_on_fresh_db(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        HistoricalStore(db_path=db)
        with closing(sqlite3.connect(db)) as conn, conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(sentiment_ingestion_audit)")}
        assert "verification_method" in cols

    def test_defaults_to_placeholder_when_not_supplied(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([self._base_doc()])
        with closing(sqlite3.connect(db)) as conn, conn:
            row = conn.execute("SELECT verification_method FROM sentiment_ingestion_audit").fetchone()
        assert row[0] == "placeholder"

    def test_persists_llm_verification_method(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([self._base_doc(verification_method="llm")])
        with closing(sqlite3.connect(db)) as conn, conn:
            row = conn.execute("SELECT verification_method FROM sentiment_ingestion_audit").fetchone()
        assert row[0] == "llm"

    def test_migration_runs_cleanly_against_pre_migration_db(self, tmp_path):
        """A DB created before this column existed must not break on the
        next HistoricalStore construction -- idempotent ALTER TABLE."""
        db = str(tmp_path / "sentiment.db")
        # Simulate a pre-PR2 DB: build the table WITHOUT verification_method.
        with closing(sqlite3.connect(db)) as conn, conn:
            conn.execute("""
                CREATE TABLE sentiment_ingestion_audit (
                    ingest_id             INTEGER PRIMARY KEY AUTOINCREMENT,
                    as_of                 TEXT    NOT NULL,
                    trading_day           TEXT    NOT NULL,
                    symbol                TEXT    NOT NULL,
                    source_name           TEXT    NOT NULL,
                    author_handle         TEXT,
                    text_content          TEXT    NOT NULL,
                    raw_sentiment_score   REAL    NOT NULL,
                    s_authority           REAL,
                    s_humanity            REAL,
                    s_verification        REAL,
                    credibility_weight    REAL,
                    is_bot                INTEGER DEFAULT 0,
                    final_weighted_score  REAL    NOT NULL,
                    fetched_at            TEXT    NOT NULL
                )
            """)
            conn.commit()

        # Constructing a HistoricalStore against this pre-migration DB must
        # not raise, and must add the missing column idempotently.
        store = HistoricalStore(db_path=db)
        with closing(sqlite3.connect(db)) as conn, conn:
            cols = {row[1] for row in conn.execute("PRAGMA table_info(sentiment_ingestion_audit)")}
        assert "verification_method" in cols

        # A second construction against the now-migrated DB must also not raise.
        HistoricalStore(db_path=db)

        # And the write path still works post-migration.
        store.save_sentiment_documents([self._base_doc()])
        with closing(sqlite3.connect(db)) as conn, conn:
            count = conn.execute("SELECT COUNT(*) FROM sentiment_ingestion_audit").fetchone()[0]
        assert count == 1


class TestSentimentLLMVerificationCache:
    """Sentiment Pipeline Phase 2 PR2 -- ``sentiment_llm_verification_cache``
    round-trip and dead-letter resilience."""

    # test_table_created_on_init: merged into
    # TestSentimentAuditDDL::test_table_created_on_init[TestSentimentLLMVerificationCache].

    def test_miss_returns_none(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        assert store.get_cached_verification("nonexistent_hash") is None

    def test_round_trip_verifiable_true(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_verification("hash1", True, 0.87)
        result = store.get_cached_verification("hash1")
        assert result == (True, pytest.approx(0.87))

    def test_round_trip_verifiable_false(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_verification("hash2", False, 0.65)
        result = store.get_cached_verification("hash2")
        verifiable, confidence = result
        assert verifiable is False
        assert confidence == pytest.approx(0.65)

    def test_repeat_save_overwrites_not_conflicts(self, tmp_path):
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)
        store.save_verification("hash3", True, 0.5)
        store.save_verification("hash3", False, 0.9)  # must not raise (PK conflict)
        result = store.get_cached_verification("hash3")
        assert result == (False, pytest.approx(0.9))

    def test_save_failure_is_swallowed(self, tmp_path, monkeypatch):
        """CONSTRAINT #6: a write failure must never raise out of this method."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated DB failure")

        monkeypatch.setattr(store, "_now_utc_iso", _boom)
        store.save_verification("hash4", True, 0.5)  # must not raise

    def test_read_failure_returns_none(self, tmp_path, monkeypatch):
        """CONSTRAINT #6: a read failure must never raise."""
        db = str(tmp_path / "sentiment.db")
        store = HistoricalStore(db_path=db)

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated DB failure")

        monkeypatch.setattr(store, "Session", _boom)
        assert store.get_cached_verification("hash5") is None
class TestRagIndexedDocs:
    """Phase 2 PR3 (RAG-Powered Portfolio Contextualizer) -- the additive
    ``rag_indexed_docs`` tracking table and its read/write helpers. This
    table deliberately never mutates ``sentiment_ingestion_audit`` itself
    (no new column, no UPDATE issued against it)."""

    def _doc(self, **overrides):
        base = dict(
            as_of=datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc),  # 10:00 ET
            symbol="AAPL",
            source_name="finnhub",
            text_content=f"test document {next(_DOC_SEQ)}",
            raw_sentiment_score=0.5,
        )
        base.update(overrides)
        return base

    # test_table_created_on_init: merged into
    # TestSentimentAuditDDL::test_table_created_on_init[TestRagIndexedDocs].

    def test_get_unindexed_sentiment_documents_returns_new_rows(self, tmp_path):
        db = str(tmp_path / "rag.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([self._doc(), self._doc(symbol="MSFT")])

        pending = store.get_unindexed_sentiment_documents(
            since=datetime(2020, 1, 1, tzinfo=timezone.utc)
        )
        assert len(pending) == 2
        assert {p["symbol"] for p in pending} == {"AAPL", "MSFT"}

    def test_indexed_document_excluded_from_pending(self, tmp_path):
        db = str(tmp_path / "rag.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([self._doc()])

        pending = store.get_unindexed_sentiment_documents(
            since=datetime(2020, 1, 1, tzinfo=timezone.utc)
        )
        ingest_id = pending[0]["ingest_id"]
        assert store.record_rag_indexed_doc(
            ingest_id=ingest_id, doc_hash="abc123", faiss_row=ingest_id
        )

        pending_after = store.get_unindexed_sentiment_documents(
            since=datetime(2020, 1, 1, tzinfo=timezone.utc)
        )
        assert pending_after == []

    def test_since_filter_excludes_older_documents(self, tmp_path):
        db = str(tmp_path / "rag.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([
            self._doc(as_of=datetime(2020, 1, 1, 14, 0, tzinfo=timezone.utc)),
            self._doc(as_of=datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc)),
        ])

        pending = store.get_unindexed_sentiment_documents(
            since=datetime(2025, 1, 1, tzinfo=timezone.utc)
        )
        assert len(pending) == 1

    def test_get_sentiment_documents_by_ingest_ids(self, tmp_path):
        db = str(tmp_path / "rag.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([self._doc(symbol="AAPL"), self._doc(symbol="MSFT")])
        pending = store.get_unindexed_sentiment_documents(
            since=datetime(2020, 1, 1, tzinfo=timezone.utc)
        )
        ids = [p["ingest_id"] for p in pending]

        result = store.get_sentiment_documents_by_ingest_ids(ids)
        assert len(result) == 2
        assert {r["symbol"] for r in result} == {"AAPL", "MSFT"}

    def test_get_sentiment_documents_by_ingest_ids_empty_list(self, tmp_path):
        db = str(tmp_path / "rag.db")
        store = HistoricalStore(db_path=db)
        assert store.get_sentiment_documents_by_ingest_ids([]) == []

    def test_record_and_count_rag_indexed_docs(self, tmp_path):
        db = str(tmp_path / "rag.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([self._doc()])
        pending = store.get_unindexed_sentiment_documents(
            since=datetime(2020, 1, 1, tzinfo=timezone.utc)
        )
        ingest_id = pending[0]["ingest_id"]

        assert store.get_rag_indexed_doc_count() == 0
        store.record_rag_indexed_doc(ingest_id=ingest_id, doc_hash="hash1", faiss_row=ingest_id)
        assert store.get_rag_indexed_doc_count() == 1

    def test_oldest_and_delete_rag_indexed_docs(self, tmp_path):
        db = str(tmp_path / "rag.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([self._doc(), self._doc(symbol="MSFT")])
        pending = store.get_unindexed_sentiment_documents(
            since=datetime(2020, 1, 1, tzinfo=timezone.utc)
        )
        for i, p in enumerate(pending):
            store.record_rag_indexed_doc(
                ingest_id=p["ingest_id"],
                doc_hash=f"hash{i}",
                faiss_row=p["ingest_id"],
                indexed_at=f"2026-07-{21 + i:02d}T00:00:00+00:00",
            )

        oldest = store.get_oldest_rag_indexed_docs(1)
        assert len(oldest) == 1
        assert oldest[0][0] == pending[0]["ingest_id"]

        assert store.delete_rag_indexed_docs([oldest[0][0]]) is True
        assert store.get_rag_indexed_doc_count() == 1

    def test_delete_rag_indexed_docs_empty_list_is_noop(self, tmp_path):
        db = str(tmp_path / "rag.db")
        store = HistoricalStore(db_path=db)
        assert store.delete_rag_indexed_docs([]) is True

    def test_record_rag_indexed_doc_write_failure_returns_false(self, tmp_path, monkeypatch):
        """CONSTRAINT #6: a write failure must never raise."""
        db = str(tmp_path / "rag.db")
        store = HistoricalStore(db_path=db)

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated DB failure")

        monkeypatch.setattr(store, "_now_utc_iso", _boom)
        assert store.record_rag_indexed_doc(ingest_id=1, doc_hash="h", faiss_row=1) is False

    def test_get_unindexed_sentiment_documents_read_failure_returns_empty(
        self, tmp_path, monkeypatch
    ):
        db = str(tmp_path / "rag.db")
        store = HistoricalStore(db_path=db)

        def _boom(*args, **kwargs):
            raise RuntimeError("simulated DB failure")

        monkeypatch.setattr(store, "_get_conn", _boom)
        result = store.get_unindexed_sentiment_documents(
            since=datetime(2020, 1, 1, tzinfo=timezone.utc)
        )
        assert result == []

    def test_does_not_mutate_sentiment_ingestion_audit_row(self, tmp_path):
        """Indexing must never write back onto the PIT-frozen audit row."""
        db = str(tmp_path / "rag.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([self._doc()])
        pending = store.get_unindexed_sentiment_documents(
            since=datetime(2020, 1, 1, tzinfo=timezone.utc)
        )
        ingest_id = pending[0]["ingest_id"]

        with closing(sqlite3.connect(db)) as conn, conn:
            before = conn.execute(
                "SELECT * FROM sentiment_ingestion_audit WHERE ingest_id = ?", (ingest_id,)
            ).fetchone()

        store.record_rag_indexed_doc(ingest_id=ingest_id, doc_hash="h", faiss_row=ingest_id)

        with closing(sqlite3.connect(db)) as conn, conn:
            after = conn.execute(
                "SELECT * FROM sentiment_ingestion_audit WHERE ingest_id = ?", (ingest_id,)
            ).fetchone()

        assert before == after
