# FMP PR 5: one merged news stream per batch of symbols

## Context

FMP PR 3 (#1601) made `/news/stock` incremental per symbol (`data/fmp_news_store.py`). The first warm cycles still ask FMP once per symbol per hour, about 215 calls. Each call is one page of up to `FMP_NEWS_INCREMENTAL_PAGE_LIMIT` (20) articles with `from` = the ET date of `covered_to - 1 day`. FMP's `from` filter is date-granular and its pages are newest-first, so every call re-downloads that symbol's newest articles even when nothing is new.

Measured on 2026-12-01 from the live store (`news.db`):
- about 547 articles in 24 hours across the 215 symbols, from 116 symbols (99 had none);
- about 10–55 genuinely new articles per hour;
- a warm cycle re-downloads about 520 articles (`min(20, articles since yesterday)` summed over symbols).

So each article is downloaded about 15 times, and about 200 of the 215 calls return nothing new.

Operator (2026-12-01): "We don't need to look at the same articles twice." Stop double and triple polling.

**Verified live (2026-12-01, 2 calls):** `/news/stock?symbols=AAPL,MSFT,NVDA,JPM,XOM&from=…&to=…&page=N&limit=8` returns one merged stream across the listed symbols, newest-first, and consistent across pages (page 1 continues where page 0 ended). Each row carries its own `symbol`.

## Design

### A. `FMPNewsStore.refresh_batch(symbols, window_start, *, now=None, deadline_exceeded=None) -> BatchRefresh` (`data/fmp_news_store.py`)
Never raises (CONSTRAINT #6). It refreshes the **warm** symbols in a few merged-stream requests and leaves every other symbol to the unchanged per-symbol `ensure_fresh` path.

1. **Shared rules.** Factor `_ensure_fresh_locked`'s retention, prune, rewalk and `usable` computation into one helper used by both paths, so the two cannot drift: `retention_start`, `prune_before`, `full_walk_due`, and `usable` = coverage reaches retention, isn't corrupt or future-skewed, and no full walk is due.
2. **Eligible symbols.**
   - Eligible: `usable`, `covered_to` not inside `RECENT_FETCH_SECONDS`, and `covered_to` no older than `NEWS_BATCH_MAX_LAG_SECONDS` (an algorithm constant, 6 h, with a comment). A lagging symbol would drag the whole batch's cursor back.
   - Everything else (cold, gap, full walk due, laggard) is skipped, so `ensure_fresh` handles it as today.
   - Upper-case and de-duplicate.
3. **Batches.** Sort eligible symbols by `covered_to` descending (symbol as a tiebreak, for determinism). Chunk into `FMP_NEWS_BATCH_SYMBOLS` (new setting, default 50). With a value ≤ 1, `refresh_batch` does nothing; that is the off switch.
4. **Locks.** For each batch, take each symbol's lock **non-blocking**. A symbol whose lock is held is dropped from this batch, because another thread is fetching it. Release every lock taken in a `finally`.
5. **The walk.**
   - `cursor = min(covered_to)` over the locked symbols.
   - Page newest-first from page 0 with `symbols=",".join(batch)`, `from` = the ET date of `cursor - 1 day` (the same date-granular overlap as today), `to` = today (UTC date, as now), and `limit = FMP_NEWS_BATCH_PAGE_LIMIT` (new setting, default 20).
   - Page at most `FMP_NEWS_MAX_PAGES` pages.
   - Check `deadline_exceeded` before each page.
   - Parse with `_parse_page` but **keep each row's `symbol`** (upper-cased). Drop rows whose symbol is not in the batch.
   - The walk is **complete** when:
     - (a) every page so far is newest-first and in order across page boundaries, **and** a page holds an article with `published <= cursor` that is already stored for its own symbol (`_known_covered`): everything newer than that article has been walked for every symbol in the batch; **or**
     - (b) a page is short (`len(raw) < limit`) or empty: the stream is exhausted back to `from`.
   - The walk is **not complete** on an FMP error, a non-list body, a deadline cut, an out-of-order stream, or hitting `FMP_NEWS_MAX_PAGES`.
6. **Write.** On a complete walk, write one `BEGIN IMMEDIATE` transaction for the whole batch:
   - per symbol, its articles (`INSERT OR REPLACE`);
   - its coverage `(covered_from, now_ts, last_full_walk, capped)`, which keeps `covered_from`, `last_full_walk` and `capped` and advances only `covered_to`;
   - its prune (same rule and `UPDATE covered_from` as `_write`).
   - Factor `_write`'s body so both paths share it (a multi-symbol variant).
   - On an incomplete walk: store the walked articles best-effort with **no** coverage change, and leave those symbols to `ensure_fresh`, which then runs today's per-symbol incremental.
   - A DB error is logged; nothing is claimed.
7. **Result.** `BatchRefresh`:
   - `requests`;
   - `batches`;
   - `refreshed` (symbols whose coverage advanced);
   - `skipped` (with reason counts: cold or gap, full walk due, recent, lagging, lock held, incomplete walk).
   
   Log one INFO line per call with these counts.

Honesty:
- Coverage advances only for symbols in a complete, ordered batch walk.
- `covered_to` is `now_ts`. Nothing published after `now` is stored or served (the existing read rule). The walk also drops rows with `published > now_ts + _FUTURE_SKEW_SECONDS`, as the per-symbol path effectively does through `_read_rows`.

### B. Use it once per cycle (`signals/news_catalyst.py`)
- In `_score_via_provider`, just before `_fetch_symbol_inputs_all(symbols, lookback)`, call a new `_prefetch_company_headlines(symbols, lookback, now)`.
- It is gated exactly like `_fetch_company_headlines_window`: `FMP_NEWS_ENABLED` and `FMP_API_KEY`.
- It calls `get_news_store().refresh_batch(symbols, _news_window_start(now, lookback), now=now)` inside `try/except` (never raises).
- The per-symbol calls that follow then find each refreshed symbol "recent" and make no request.
- No other consumer changes:
  - `FMPNewsSource` passes `require_through`, so it still asks per symbol when it runs later. It isn't in the default `SENTIMENT_SOURCES`; say so in the docs.
  - The on-demand pilots and agent-sentiment reads are unchanged.

### C. Settings (`settings.py`, `shared/env_io.py` `ALLOWED_KEYS`, `pilots/settings_domains.py`)
- `FMP_NEWS_BATCH_SYMBOLS: int = 50` (ge=0, le=200). The description says ≤ 1 disables batching.
- `FMP_NEWS_BATCH_PAGE_LIMIT: int = 20` (ge=1, le=250).
- Add both to the FMP group in `pilots/settings_domains.py::_FMP_GROUPS`. **Also add the four PR 3 settings that were left out of it:** `FMP_NEWS_INCREMENTAL_PAGE_LIMIT`, `FMP_EARNINGS_NEAR_EVENT_DAYS`, `FMP_EARNINGS_STALE_HOURS`, `FMP_DIVIDENDS_STATIC_TTL_SECONDS` (a follow-up noted at the PR 3 merge). Check the settings-domain tests for any coverage list that must change.
- Run whatever regenerates or pins the settings census/liveness, if a test requires it (the `rule-study-amendment` skill says PRs no longer regenerate them; follow the test).

### D. Ledger
`data/fmp_usage.py` (PR 4) records a `symbol` attribution column. Check how a comma-joined `symbols` value is recorded. Store it as is, or store the batch's first symbol plus `+N`, whichever the PR 4 code makes natural. Keep it bounded (say, 64 characters) and never fail a request.

## Tests (`tests/test_fmp_pr5_news_batched_stream.py`)
Use a fake `data.fmp_client.stock_news` that serves a merged, newest-first stream for a `symbols` list, honouring `page`, `limit` and `from`, and records each call.
1. **Warm steady state.** 3 warm symbols with stored coverage and a new article for one of them. One `refresh_batch` call makes one request (`symbols` holds all 3). The new article is stored, all 3 symbols' `covered_to` equals `now`, and a following per-symbol `ensure_fresh` for each makes **zero** requests (`mode == "recent"`).
2. **Several pages.** More new articles than one page: the walk pages until a page holds a known article with `published <= cursor`. Exact call count.
3. **Short page stops the walk:** a quiet batch is one request.
4. **Incomplete walks claim nothing:** an FMP error on page 1, a deadline cut, an out-of-order page, or `FMP_NEWS_MAX_PAGES` reached. No `covered_to` advances. Each symbol then gets today's per-symbol incremental in `ensure_fresh`.
5. **Not eligible:** cold, gap, full walk due, recent, and lagging symbols are skipped by `refresh_batch` and handled by `ensure_fresh` exactly as before. Assert which requests happened.
6. **Lock held:** a symbol whose lock another thread holds is dropped from the batch, and `refresh_batch` returns without waiting.
7. **Chunking:** 120 warm symbols with `FMP_NEWS_BATCH_SYMBOLS=50` make 3 batches of 50/50/20, ordered by `covered_to` descending. With the setting at 1, there are zero requests.
8. **Rows for a symbol outside the batch** are dropped. **Rows published after `now`** are never stored or served (perturbation: add a future row, and the served window is bit-identical).
9. **Prune and retention:** matches the per-symbol path for the same symbol (shared helper).
10. **DB write failure:** no coverage claimed, never raises, logged.
11. **Catalyst integration:** `_score_via_provider` over N warm symbols makes `ceil(N/50)` news requests, not N. Scores are identical to the per-symbol path on the same fake stream.
12. **Settings:** defaults; ≤ 1 disables; `ALLOWED_KEYS`; settings domains contain the 6 keys.

The existing `tests/test_fmp_news_store.py` and the news catalyst tests must pass unchanged.

## Docs
- `docs/FMP_INTEGRATION.md`: a new §17, "News: one merged stream per batch". Give the before/after numbers (to be filled from the ledger after deploy).
- `data/fmp_news_store.py` module docstring: add a step 0, "batch refresh".
- `docs/architecture/data-layer.md`: one line.
- `docs/architecture/testing.md`: add a row.
- `.claude/fmp_pr5_news_batched_stream_{implementation_plan,task,walkthrough}.md`.
- CLAUDE.md: no rule change.

## Expected effect
About 215 news calls and about 520 re-downloaded articles (about 0.3 MB) per warm hourly cycle become about 5 calls carrying roughly the new articles plus one page of overlap per batch (about 30–60 KB). That's about one-tenth of today's warm cost and about 1/300 of the cold per-cycle cost before PR 3 (16 MB).

Paper behaviour: unchanged. The catalyst sees the same stored articles; only how they are fetched changes.

## Delivery
- Branch `fmp-pr5-news-batched-stream` from main after FMP PR 4 merges.
- Targeted tests, then `make local-ci ARGS="--profile quick"` (runtime tier). It does not touch `conftest.py` or `tests/_*.py`; if it does, run the full gate.
- An Opus batch review via the API (about $0.6), with the findings fixed.
- Merge, deploy with a Mac fast-forward and a daemon restart between cycles, then compare the ledger.


## Review round note (2026-12-01)

Appended after review; the plan above is unchanged. FMP's `/news/stock` was probed live on the real key and answers
only for the FIRST 25 symbols of `symbols=` (24 or 25 symbols: the last-listed symbol's articles come back; 26 or
50: symbols past position 25 are silently dropped, no error). Therefore: the chunk is `min(FMP_NEWS_BATCH_SYMBOLS,
25)` enforced in code, `FMP_NEWS_BATCH_SYMBOLS` defaults to 20 with `le=25` (replacing "50, le=200" in section C),
the expected call count is about 11 per warm cycle, a stream row for a non-member symbol makes the walk
incomplete, symbols whose batch hit the page ceiling leave batching for the rest of the ET day, and holding
member locks across a batch's pages is documented.
