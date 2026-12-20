"""Cross-cycle dedup of sentiment_ingestion_audit (doc_key + UNIQUE index) and
the one-off cleanup script scripts/dedupe_sentiment_audit.py.

Before the fix every cycle re-inserted its whole lookback window, so the live
table held ~45 copies of each document
(docs/known_issues/sentiment_audit_duplicate_rows_2026_11.md).
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timezone

from data.historical_store import HistoricalStore
from scripts import dedupe_sentiment_audit as dedupe


def _doc(text="headline", as_of=datetime(2026, 7, 21, 14, 0, tzinfo=timezone.utc), **kw):
    base = dict(
        as_of=as_of, symbol="AAPL", source_name="fmp_news",
        text_content=text, raw_sentiment_score=0.5,
    )
    base.update(kw)
    return base


def _count(db):
    with closing(sqlite3.connect(db)) as c, c:
        return c.execute("SELECT COUNT(*) FROM sentiment_ingestion_audit").fetchone()[0]


class TestSaveIsIdempotentAcrossCycles:
    def test_same_document_saved_by_two_cycles_is_one_row(self, tmp_path):
        db = str(tmp_path / "s.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([_doc("a"), _doc("b")])
        store.save_sentiment_documents([_doc("a"), _doc("b"), _doc("c")])
        assert _count(db) == 3

    def test_first_archived_copy_is_the_one_kept(self, tmp_path):
        db = str(tmp_path / "s.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([_doc("a", raw_sentiment_score=0.1)])
        store.save_sentiment_documents([_doc("a", raw_sentiment_score=0.9)])
        with closing(sqlite3.connect(db)) as c, c:
            assert c.execute("SELECT raw_sentiment_score FROM sentiment_ingestion_audit").fetchall() == [(0.1,)]

    def test_symbol_case_is_one_document(self, tmp_path):
        db = str(tmp_path / "s.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([_doc("a", symbol="aapl"), _doc("a", symbol="AAPL")])
        assert _count(db) == 1

    def test_different_time_source_or_symbol_are_distinct(self, tmp_path):
        db = str(tmp_path / "s.db")
        store = HistoricalStore(db_path=db)
        store.save_sentiment_documents([
            _doc("8-K"),
            _doc("8-K", as_of=datetime(2026, 7, 21, 15, 0, tzinfo=timezone.utc)),
            _doc("8-K", source_name="edgar"),
            _doc("8-K", symbol="MSFT"),
            _doc("8-K", author_handle="@someone"),
        ])
        assert _count(db) == 5

    def test_aggregate_is_not_skewed_by_repeat_cycles(self, tmp_path):
        """An early-in-the-day doc archived by more cycles used to get more
        weight in the day's weighted mean; now each document counts once."""
        db = str(tmp_path / "s.db")
        store = HistoricalStore(db_path=db)
        early = _doc("early", final_weighted_score=1.0, credibility_weight=1.0)
        late = _doc("late", final_weighted_score=0.0, credibility_weight=1.0,
                    as_of=datetime(2026, 7, 21, 18, 0, tzinfo=timezone.utc))
        for _cycle in range(5):
            store.save_sentiment_documents([early])
        store.save_sentiment_documents([early, late])
        day = HistoricalStore.resolve_trading_day(early["as_of"])
        agg = store.get_sentiment_aggregate_by_symbol(day)
        assert agg["AAPL"]["credibility_weighted_sentiment"] == 0.5


def _legacy_db_with_duplicates(path):
    """A pre-fix table: no doc_key column, three copies of one document."""
    with closing(sqlite3.connect(path)) as c, c:
        c.execute("""
            CREATE TABLE sentiment_ingestion_audit (
                ingest_id INTEGER PRIMARY KEY AUTOINCREMENT,
                as_of TEXT NOT NULL, trading_day TEXT NOT NULL, symbol TEXT NOT NULL,
                source_name TEXT NOT NULL, author_handle TEXT, text_content TEXT NOT NULL,
                raw_sentiment_score REAL NOT NULL, s_authority REAL, s_humanity REAL,
                s_verification REAL, credibility_weight REAL, is_bot INTEGER DEFAULT 0,
                final_weighted_score REAL NOT NULL, fetched_at TEXT NOT NULL,
                verification_method TEXT DEFAULT 'placeholder')
        """)
        rows = [("2026-07-21T14:00:00+00:00", "2026-07-21", "AAPL", "fmp_news", None, text,
                 0.5, None, None, None, None, 0, 0.5, "2026-07-21T15:00:00", "placeholder")
                for text in ("a", "a", "a", "b")]
        c.executemany(
            "INSERT INTO sentiment_ingestion_audit (as_of, trading_day, symbol, source_name, "
            "author_handle, text_content, raw_sentiment_score, s_authority, s_humanity, "
            "s_verification, credibility_weight, is_bot, final_weighted_score, fetched_at, "
            "verification_method) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", rows)


class TestLegacyMigrationAndCleanup:
    def test_migration_builds_unique_index_on_a_table_that_has_duplicates(self, tmp_path):
        db = str(tmp_path / "legacy.db")
        _legacy_db_with_duplicates(db)
        store = HistoricalStore(db_path=db)
        with closing(sqlite3.connect(db)) as c, c:
            cols = {r[1] for r in c.execute("PRAGMA table_info(sentiment_ingestion_audit)")}
            idx = {r[1] for r in c.execute("PRAGMA index_list(sentiment_ingestion_audit)")}
        assert "doc_key" in cols
        assert "idx_sentiment_audit_doc_key" in idx
        # New writes are deduplicated from now on.
        store.save_sentiment_documents([_doc("z"), _doc("z")])
        assert _count(db) == 5

    def test_dry_run_changes_nothing(self, tmp_path, capsys):
        db = str(tmp_path / "legacy.db")
        _legacy_db_with_duplicates(db)
        HistoricalStore(db_path=db)
        assert dedupe.main(["--db", db]) == 0
        assert _count(db) == 4
        assert "duplicate rows:       2" in capsys.readouterr().out

    def test_apply_keeps_first_copy_and_stamps_key(self, tmp_path):
        db = str(tmp_path / "legacy.db")
        _legacy_db_with_duplicates(db)
        store = HistoricalStore(db_path=db)
        assert dedupe.main(["--db", db, "--apply"]) == 0
        with closing(sqlite3.connect(db)) as c, c:
            rows = c.execute(
                "SELECT ingest_id, text_content, doc_key FROM sentiment_ingestion_audit ORDER BY ingest_id"
            ).fetchall()
        assert [(r[0], r[1]) for r in rows] == [(1, "a"), (4, "b")]
        assert all(r[2] for r in rows)
        # A later cycle re-archiving "a" is now a no-op against the stamped row.
        store.save_sentiment_documents([_doc("a")])
        assert _count(db) == 2

    def test_apply_prefers_an_already_keyed_row_and_spares_rag_references(self, tmp_path):
        db = str(tmp_path / "legacy.db")
        _legacy_db_with_duplicates(db)
        store = HistoricalStore(db_path=db)
        # A post-deploy keyed copy of "a" (ingest_id 5) plus a RAG reference to
        # row 2: the keyed row is kept, row 2 is spared, rows 1 and 3 go.
        with closing(sqlite3.connect(db)) as c, c:
            c.execute("DELETE FROM sentiment_ingestion_audit WHERE ingest_id = 4")
        store.save_sentiment_documents([_doc("a")])  # keyed copy, ingest_id 5
        with closing(sqlite3.connect(db)) as c, c:
            c.execute("INSERT INTO rag_indexed_docs (ingest_id, doc_hash, faiss_row, indexed_at) VALUES (2, 'h', 0, '2026-07-22')")
        assert dedupe.main(["--db", db, "--apply"]) == 0
        with closing(sqlite3.connect(db)) as c, c:
            ids = [r[0] for r in c.execute("SELECT ingest_id FROM sentiment_ingestion_audit ORDER BY ingest_id")]
        assert ids == [2, 5]
