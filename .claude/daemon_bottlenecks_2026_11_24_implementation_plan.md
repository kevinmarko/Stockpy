# Daemon + API bottleneck fixes (2 waves, 5 agents)

## Context
The 2026-11-24 bottleneck review measured post-#1297 daemon cycles at 41–67 s warm and 100–300 s cold
(36 symbols). Most of that is rate-limited, serialized network work in the strategy step
(sentiment ingest, news headlines, sector heat, attention), a fundamentals cache that expires
for every symbol at once, and unexplained forecasting time. The API servers also have blocking
calls in `async def` handlers and an N+1 endpoint. These are enhancements to existing features
(allowed under the freeze; "Everything else" tier → plan + PR). Goal: cold cycle ≈50–70 s, warm
≈25–35 s, with no change to what any signal or ledger stores except where stated.

Operator asked: **Wave 1 = sentiment fixes with 2 agents; Wave 2 = everything else with 3 agents.**
Agents work in this worktree on disjoint files, don't commit. I review, run tests, commit, PR,
merge each wave. Neither wave edits `.env` (hook-blocked). The config cleanup goes to the operator
(see the end of this file).

**Shared rule for every agent:** don't edit `tests/_process_global_caches.py`, `CLAUDE.md` or
`docs/`. Report any new module-global cache (name + reset function) so I can register it. Run
targeted tests only, never `make ci` or `local-ci` (16 GB Mac). Never fabricate (CONSTRAINT #4)
and fail closed (#6). New tunables ship **on** with the working default.

---

## Wave 1: sentiment (branch `sentiment-ingest-bottlenecks`)

### Agent A: GDELT ingest + sector heat
Files: `data/sentiment_sources.py`, `data/historical_store.py` (one new read method), tests.
1. **Per-(symbol, source) high-water mark** in `CompositeSentimentSource.fetch_all`. When the caller
   passes no `since`, each source gets `since = max(lookback_start, newest stored as_of for
   (symbol, source) − SENTIMENT_INGESTION_HWM_OVERLAP_HOURS)`.
   - The overlap is a new setting, default 24, so late-arriving docs still land.
   - The newest stored `as_of` comes from one grouped query per cycle (cached in `reset_cycle`) via
     a new `HistoricalStore.get_sentiment_high_water_marks()` on `sentiment_ingestion_audit`.
   - It is safe because the returned docs are only archived (INSERT OR IGNORE on `doc_key`) and
     scoring reads the DB aggregate (`news_catalyst._read_sentiment_credibility_aggregate`), so
     stored content is unchanged.
   - The first backfill still honors the lookback. An explicit `since` (from
     `scripts/backfill_sentiment_history.py`) bypasses the high-water mark.
   - This also makes the live `fmp_news` and 400-day lookback cheap (about 1 page per symbol).
2. **GDELT windows newest-first** in `GDELTSource.fetch`, so a truncated budget keeps the most
   recent news.
3. **Deadline-aware retries**: `_gdelt_get(..., deadline=None)` skips a retry sleep (and the
   throttle wait) that would pass the deadline and raises `GDELTUnavailable`. Pass
   `self.deadline` from `_fetch_window`.
4. **Timeout and breaker**:
   - Use `timeout=(3, 5)` (connect, read) for the GDELT artlist and timelinevol calls, via a new
     setting `GDELT_REQUEST_TIMEOUT_SECONDS` (read timeout, default 5).
   - `_gdelt_note_success` clears an open cooldown only after `GDELT_COOLDOWN_CLEAR_SUCCESSES`
     consecutive successes (default 2). It still resets the failure counter.
5. **Sector heat cache**: memoize `compute_sector_heat_factors` per (sector, lookback, sigma, ET
   date) with a TTL of `SECTOR_HEAT_CACHE_TTL_SECONDS` (default 21600). Only real values are
   cached; a failed sector is never cached as a value. Add a reset function.
   - Disclose in the PR: the intraday heat value now refreshes every 6 h instead of hourly.

Tests: `tests/test_sentiment_sources*.py` plus a new `tests/test_sentiment_ingest_bottlenecks_2026_11_24.py`:
- the high-water mark narrows `since`, the overlap is honored, and an explicit `since` wins;
- windows go newest-first;
- a retry past the deadline is skipped without sleeping (monkeypatched `time.sleep` and clock);
- the cooldown needs N successes to clear;
- a sector-heat cache hit makes no GDELT call, and a failure isn't cached.

### Agent B: news headlines + attention
Files: `signals/news_catalyst.py`, `data/attention_sources.py`, tests.
1. **Incremental headline fetch**: keep a module-level per-symbol cache of normalized FMP articles
   in `_fetch_company_headlines_fmp`.
   - On the next cycle, fetch pages newest-first and stop when a page reaches an article already
     cached (by url + publishedDate). Merge the new articles and trim to the `lookback_days`
     window.
   - Results stay identical to a full fetch, minus articles FMP added late inside an
     already-fetched range. Bound that gap with a full refetch at least every
     `NEWS_HEADLINE_FULL_REFRESH_SECONDS` (default 21600), and on an ET date change.
   - Locked, `pop(key, None)` expiry, plus a reset function.
2. **Batched FinBERT cache read**: add `HistoricalStore.get_finbert_scores(hashes) -> dict`, one
   chunked `IN (...)` SELECT. `score_headlines` uses it instead of one SELECT per headline.
   - This is the only `historical_store.py` change; coordinate with A by appending a separate
     method and touching nothing else.
3. **pytrends overlay** (`_fetch_pytrends_attention_score`):
   - Skip it when `data.google_trends_client.is_in_cooldown()` is true.
   - Add its own 429 cooldown (3 consecutive 429s → 300 s), so per-symbol 429s stop.
4. **Wikipedia 404 negative cache**: a title that 404s is remembered for the UTC day and returns
   NaN without a request. Add it to `reset_attention_caches()`.

Tests: `tests/test_news_catalyst*.py`, `tests/test_attention_sources*.py` plus a new
`tests/test_news_attention_bottlenecks_2026_11_24.py`:
- an incremental fetch stops at a known article and the merged set equals a full fetch;
- the full refresh fires after the TTL or a date change;
- the batched FinBERT read equals per-row reads;
- the pytrends cooldown skips calls, and a 404 is negative-cached.

---

## Wave 2: everything else (branch `daemon-api-bottlenecks`, after Wave 1 merges)

### Agent C: forecasting step
Files: `forecasting_engine.py`, `forecasting/forecast_tracker.py`, tests.
1. **Per-phase timers** aggregated per cycle (fits, CNN-LSTM, Prophet, tracker read, tracker
   write, lock wait), logged once per cycle in the existing QuantTelemetry style (like
   `_bump_guard_stat`). This measures the 28–130 s before anything is optimized blind.
2. **One transaction per symbol** for the ledger writes: `update_actuals` plus the 4×
   `record_forecasts` share one commit instead of about 5. Use a `ForecastTracker.batch()`
   context manager that defers the commit; the rows written stay byte-identical.
3. **Pass the cycle's bars** to `update_actuals` (`bars=`) so it doesn't build a store or
   live-fetch. Fall back to today's path for the substituted (yfinance) frames, so the scale-check
   rules hold.
- No model memoization in this PR; it saves about 6 s, and Monte Carlo is unseeded.

### Agent D: fundamentals fetch
Files: `data/market_data.py`, tests.
1. **Beta from stored bars**: `_compute_beta` reads symbol and SPY daily closes through
   `HistoricalStore` first. It does a network fetch only when the stored history is too short;
   otherwise beta is `None`, never 0.0. This drops one 2-year EOD pull per symbol.
2. **Staggered expiry**: give each symbol a deterministic hash jitter of −20%..0 on
   `FUNDAMENTALS_CACHE_TTL_SECONDS` (memory and disk), so 36 symbols don't expire in one cycle.
3. **Slow-moving endpoints** (profile, shares-float, dividends) get their own longer TTL,
   `FUNDAMENTALS_STATIC_TTL_SECONDS` (default 86400). Quote and TTM metrics keep the existing TTL.

### Agent E: API servers
Files: `api/metrics_api.py`, `api/data_api.py`, `pilots/retrospective_composer.py`,
`observability/observability.py` (or wherever `/observability/summary` is built), `pilots/scoring.py`, tests.
1. **Blocking calls**: run `metrics_api.get_sentiment`'s `_fetch_bars` and GARCH fit through
   `asyncio.to_thread`, and do the same for `data_api` `POST /data/sync` `fetch_account_snapshot`.
2. **Retrospective N+1**: in `compose_retrospectives_batch`, prefetch bars once per distinct
   symbol and pass them down. Reuse one `TransactionsStore` per batch.
3. **Read-only bar live fetch**: add a per-(symbol, lookback, ET date) TTL cache (default 900 s)
   for the frames read-only `HistoricalStore` callers in the API processes live-fetch.
   - This lives in the API-side callers (a helper in `metrics_api`/`data_api`/the composer), not
     in `historical_store.py`, to stay off the daemon path.
4. **`/observability/summary`**:
   - read the risk-gate block log's last 100 lines from the file's end;
   - read `account_snapshot_history()` once;
   - cache the payload for 10 s.
5. **`load_snapshot`**: cache it by mtime and size, returning a copy (or read-only use only).

### Deferred (operator decision, not in either wave)
- Running the Pilots API as its own process instead of inside the daemon. This changes the live
  process topology and `com.investyo.stack`; raise it separately.
- The restart churn after every merge, and persisting in-memory caches across restarts.

---

## Docs (part of each wave's PR)
- New `docs/known_issues/daemon_cycle_bottleneck_review_2026_11_24.md` for the findings, fixes,
  measured before/after and disclosed limits. Wave 2 appends to it.
- `docs/known_issues/daemon_strategy_step_network_bottleneck_2026_11.md`: correct "ARIMA/HW ~55 s"
  (measured 0.03 s per symbol) and point to the new doc.
- `docs/architecture/data-layer.md`: sentiment high-water mark, fundamentals TTLs.
  `docs/architecture/signal-engines.md`: forecasting telemetry.
- Regenerate settings liveness/census docs for the new settings (`--write` scripts).
- `.claude/` artifacts: `daemon_bottlenecks_2026_11_24_implementation_plan.md`, `..._task.md`,
  `..._walkthrough.md`.

## Verification
- Each agent runs its targeted tests green, then I re-run them plus
  `tests/test_process_global_cache_isolation.py` and the settings census tests.
- `make local-ci` once per wave (serialized), with its table in the PR.
- **Live check after merge**:
  - kickstart the stack and run two daemon cycles (`trigger_run()`);
  - compare the `Pipeline step '…' finished in` lines with the 11-23 baseline (strategy 56–153 s,
    forecasting 26–130 s);
  - Wave 2's phase timers show where forecasting time goes;
  - for Wave 2's API items, hit `/observability/summary` and the sentiment endpoint against the
    live backend.
- The PRs state which defaults changed (new settings, all on).

## Operator-side config (can't be done by an agent)
In `.env`:
- `SENTIMENT_INGESTION_LOOKBACK_DAYS` 400 → 1–7;
- consider removing `fmp_news` (and `gdelt`) from the `SENTIMENT_SOURCES` runtime-flags override;
- `SENTIMENT_LLM_VERIFICATION_PROVIDER=claude` points at a removed provider.

After Wave 1, the high-water mark makes the first two cheap even if they're left as they are.
