# ML / sentiment / webapp efficiency fixes — implementation plan

**Scope change (2026-11-22):** the PIT feature-cache overwrite fix (separate training folder, `ticker` index) moved to the parallel session's branch `sentiment-audit-dedup-and-pit-cache-split`; it is not in this PR. This PR keeps the sentiment audit dedup, the panel speedup + PIT fundamentals guard, `train_lgbm` and the webapp changes.

Follow-up to the 2026-11-22 codebase review. The five items were left unranked in the review
and then checked against the live DB and code; two turned out to be data-integrity bugs. The
operator asked to fix all five ("Fix all five") after reviewing the proposed fixes, which
stand in for this plan's review.

## 1. Sentiment audit duplicates (live: 1.2M rows, 26.6k documents)
- `sentiment_ingestion_audit.doc_key` = sha256(source|SYMBOL|as_of|author|text), UNIQUE index, added
  by an additive migration (NULLs keep the index buildable on the legacy table).
- `save_sentiment_documents` writes the key with `INSERT OR IGNORE`.
- `scripts/dedupe_sentiment_audit.py`: dry run by default; `--apply` keeps one row per document
  (keyed row, else first archived), spares RAG-referenced rows, stamps keys. Not run by the
  agent: deleting live rows is the operator's call.

## 2. PIT feature cache overwritten by training runs
- Moved to the parallel session (see scope change).

## 3. Training panel speed (+ PIT fundamentals write-date guard)
- `_pit_price_features`: each ticker's ROC/RSI/realized-vol once for all as-of dates, reading
  the value at each strict prefix's last bar (causal recursions → same numbers).
- `_PitFundamentalsLookup` + `HistoricalStore.get_fundamentals_pit_rows`: one read per symbol.
- `get_fundamentals_asof` / `get_fundamentals_raw_json_asof` also require `as_of <= date`.
- Labels and `t1` assembled with positional gathers instead of per-event `.loc` writes.

## 4. `train_lgbm._long_short_returns`
- One `ranker.predict` per slice instead of per date.

## 5. Webapp
- `http()`: identical plain GETs in flight share one request.
- `offlineCache`: `writeCacheEntryThrottled` (once per 15 s per path), evict-oldest-and-retry
  on quota errors.

## Documentation
- New: `docs/known_issues/sentiment_audit_duplicate_rows_2026_11.md`,
  `docs/known_issues/pit_fundamentals_write_date_guard_2026_11.md` (indexed in the README).
- `docs/architecture/{data-layer,ml-and-reports,webapp-and-gui,testing}.md`.
- `SENTIMENT_INGESTION_LOOKBACK_DAYS` help text (it claimed a cross-cycle dedup that did not
  exist); regenerated settings docs.
- CLAUDE.md/AGENTS.md: no rule changed, no edit.

## Verification
- Equivalence tests vs the per-date reference (price features, labels, t1, fundamentals).
- Targeted suites, full webapp vitest, typecheck, live-backend browser check, `make local-ci`.
