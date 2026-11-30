# Sentiment audit table stored ~45 copies of every document (2026-11)

**Status: Fixed (2026-11-22)** for new writes; **old rows already cleaned (confirmed 2026-11-30).**
The operator's dry run of `scripts/dedupe_sentiment_audit.py` on the live DB on 2026-11-30 reported
46,472 rows = 46,472 distinct documents, 0 duplicate rows, 0 RAG-referenced rows to keep and 0 rows
to stamp: nothing is left to remove, so `--apply` is not needed. A week of cycles after the fix added
no copies, so the UNIQUE `doc_key` is holding.

## Symptom

On the live DB, `sentiment_ingestion_audit` held **1,207,362 rows but only 26,598 distinct
documents** (same source, symbol, `as_of`, author and text): about 45 copies each, and one EDGAR 8-K
row 51,294 times. It grew by about 10k rows a day and is a large part of the 1 GB
`quant_platform.db`. The deployment runs `SENTIMENT_INGESTION_ENABLED=true` with
`SENTIMENT_INGESTION_LOOKBACK_DAYS=400`.

## Root cause

Every cycle `NewsCatalystSignal` calls `CompositeSentimentSource.fetch_and_archive` for each
symbol, which re-fetches the whole lookback window and archives everything it returns.
`fetch_all()`'s dedup (`seen_hashes`) lives for one call only, and the table had no unique
key, so `HistoricalStore.save_sentiment_documents` (a plain `INSERT`) wrote the same
documents again every cycle. The `SENTIMENT_INGESTION_LOOKBACK_DAYS` help text claimed a
"rolling dedup hash" absorbed the overlap between cycles; there was none.

Effects:
- Storage and write cost growing with (documents in the window × cycles).
- `get_sentiment_aggregate_by_symbol` (read by `news_catalyst` every cycle) is a weighted mean
  over a day's rows. Copies mostly cancel, but a document published earlier in the day had been
  archived by more cycles, so it carried more weight.
- `data/rag_index.py` embeds every un-indexed audit row, one call per row. Its index is still
  empty on this machine, so no embedding calls were spent on copies yet; it would have embedded
  each copy.

## Fix

- New column `doc_key` = sha256(`source|SYMBOL|as_of|author|text`)
  (`HistoricalStore.sentiment_doc_key`) with a UNIQUE index
  (`idx_sentiment_audit_doc_key`), added by the additive migration
  `_migrate_add_sentiment_doc_key`. `save_sentiment_documents` writes it and uses
  `INSERT OR IGNORE`, so a document an earlier cycle archived is a no-op and the first
  archived copy is the one kept.
- Rows written before the column existed have `doc_key` NULL (SQLite treats NULLs as distinct,
  so the index builds on the existing table). Until the cleanup runs, each old document can
  gain one keyed copy.
- `scripts/dedupe_sentiment_audit.py`: a dry run by default (counts only). With `--apply` it
  keeps one row per document (an already-keyed row, else the first archived), never deletes a
  row `rag_indexed_docs` references, deletes the other copies and stamps `doc_key` on the kept
  rows, all in one transaction. Stop the daemon and back up the DB first. It does not
  `VACUUM`.

Not changed: the fetch itself still re-reads the full 400-day window each cycle (that is the
operator's `SENTIMENT_INGESTION_LOOKBACK_DAYS`); credibility scoring still sees the whole
cycle's batch, so scores are unchanged.

## Tests

`tests/test_sentiment_audit_dedup.py`. Fixtures that seeded N identical documents to mean N
different ones now give each a unique text.
