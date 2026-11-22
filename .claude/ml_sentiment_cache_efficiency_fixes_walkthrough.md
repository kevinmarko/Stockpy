# ML / sentiment / webapp efficiency fixes — walkthrough

Five items from the 2026-11-22 review, verified against the live DB and code before fixing.

## 1. Sentiment audit duplicates — `data/historical_store.py`
Measured: 1,207,362 rows, 26,598 distinct documents (about 45×), +10k rows/day. The cause was
the per-cycle re-fetch of the 400-day window plus a per-call-only dedup and no unique key.
`doc_key` (source, symbol, as_of, author, text) + UNIQUE index + `INSERT OR IGNORE` make a repeat a no-op; the first archived copy
wins. The migration adds a nullable column, so the index builds even though the table already
holds duplicates. `scripts/dedupe_sentiment_audit.py --apply` cleans the old rows (not run here).
Three test files seeded "N documents" as N identical rows and now use unique text.

## 2. PIT cache overwrite
Not in this PR: the parallel session (`sentiment-audit-dedup-and-pit-cache-split`) owns it.

## 3. Training panel — `ml/training_data.py`
`_pit_price_features` computes the six price features once per ticker for all as-of dates.
Wilder `ewm(adjust=False)`, `diff` and `pct_change` are causal recursions, so the value at a
prefix's last bar equals the value computed on the prefix. The realized-vol windows use
`np.std(ddof=1)`, which was bit-identical to the old pandas `Series.std` on every window tested.
`tests/test_training_panel_vectorized.py` compares against the old per-date path (features,
labels, `t1`) and runs a future-perturbation lookahead check. Fundamentals come from one read
per symbol (`get_fundamentals_pit_rows`) instead of one query per (date, ticker). Benchmark:
100 tickers × 3,000 bars, step 5: 92.6 s → 6.7 s.

PIT guard: `get_fundamentals_asof` ignored the write date, so a snapshot fetched later but
labelled with an older quarter end could leak backwards. Both PIT reads now require
`as_of <= date` and break ties by `as_of`. No live row was affected (only EDGAR rows have a
`report_date`, with `as_of = report_date`).

`_pit_ticker_row` stays as the reference implementation (tests and `_causal_rsi` use it).

## 4. `scripts/train_lgbm.py`
One `ranker.predict` per slice (row-wise scores, so identical spreads); about 10× less predict
time per CPCV trial (0.34 s → 0.03 s per slice in a microbenchmark).

## 5. Webapp — `webapp/src/api/client.ts`, `offlineCache.ts`
Identical plain GETs in flight share one request. Verified in the browser against the live
backend: three concurrent `getPortfolio()` calls → one request (401 there: no token in this
worktree). Offline-cache writes are throttled to once per 15 s per path, and a quota error
evicts the oldest half of the cache's entries and retries once.

## Not done / limits
- The 400-day re-fetch per cycle itself is unchanged (operator setting).
- The duplicate cleanup is the operator's to run.
- No `AbortController` threading for superseded requests (reviewer suggestion; not needed for
  the duplicate-request fix).
- Live DB also holds 300 `_fakemarket`/`_fm` fundamentals rows (Aug–Nov), likely test
  leakage; not touched here.
