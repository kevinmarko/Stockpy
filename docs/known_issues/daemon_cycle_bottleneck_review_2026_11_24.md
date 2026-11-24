# Daemon cycle bottleneck review (2026-11-24)

**Status:**
- Wave 1 (sentiment ingest, news headlines, sector heat, attention) is fixed. The live before/after
  timing is still to be measured.
- Wave 2 (forecasting, fundamentals, API servers) and the review-round fixes are below.

**Plan:** `.claude/daemon_bottlenecks_2026_11_24_implementation_plan.md`

## Baseline (post-#1297 cycles, 2026-11-23, 36 symbols)

| Step | Warm | Cold (after restart or cache expiry) |
|---|---|---|
| StrategyEvalStep | 41–67 s | 100–153 s |
| ForecastingStep | 26–60 s | up to 130 s |
| AsyncDataFetchStep | 13–17 s | 112 s when the fundamentals cache expires (every symbol expires together) |

The daemon was restarted about 15 times on 11-23, once per merge (no hot reload). Each restart
empties every in-memory cache, so cold cycles were the common case that day.

## Findings, fixed in Wave 1

1. **GDELT sentiment ingest: 30–50 s per cycle.**
   - The live `.env` has `SENTIMENT_INGESTION_LOOKBACK_DAYS=400`. GDELT clamps that to 90 days, which is
     13 seven-day windows per symbol, walked oldest-first, each behind a 5 s cross-process throttle.
   - Every cycle re-fetched the whole window, although the documents are only archived (INSERT OR IGNORE
     on `doc_key`) and scoring reads the DB aggregate.
   - Retry sleeps ignored the cycle deadline.
   - One success during a 429 storm cleared the cooldown, so the storm re-armed straight away.
   - **Fix:**
     - a per-(symbol, source) high-water mark with a 24 h overlap;
     - windows run newest-first;
     - deadline-aware throttle and retries;
     - a 3 s connect / 5 s read timeout;
     - a probation period before the cooldown clears (2 successes).
2. **NewsCatalyst FMP headlines: 17–33 s.**
   - Up to 10×100 articles over 60 days were re-paged for every symbol every hour, uncached.
   - Each headline also cost one SQLite SELECT for its FinBERT cache entry.
   - **Fix:** an incremental per-symbol headline cache (a full refresh every 6 h and on each new ET date)
     and a batched FinBERT cache read.
3. **Sector heat:** one uncached GDELT timelinevol call per sector per cycle. **Fix:** a per-(sector,
   lookback, sigma, ET date) memo with a 6 h TTL.
4. **Attention (display-only): 5–17 s.**
   - pytrends built a client per symbol and returned 429 every time, with no cooldown.
   - Wikipedia titles that 404 were re-requested every cycle.
   - **Fix:** skip pytrends while the shared Google Trends cooldown is open, plus a cooldown of its own
     (3×429 → 300 s); a Wikipedia 404 is remembered for the UTC day.

### New settings (all on by default)

| Setting | Default |
|---|---|
| `SENTIMENT_INGESTION_HWM_OVERLAP_HOURS` | 24 |
| `GDELT_REQUEST_TIMEOUT_SECONDS` | 5 |
| `GDELT_COOLDOWN_CLEAR_SUCCESSES` | 2 |
| `SECTOR_HEAT_CACHE_TTL_SECONDS` | 21600 |
| `NEWS_HEADLINE_FULL_REFRESH_SECONDS` | 21600 |

### Disclosed behaviour changes and limits

- **Sector heat can be up to 6 h stale** within one ET date. It used to be recomputed hourly.
- **Cross-source dedup is weaker.**
  - Each source now gets its own window, so a lower-priority source with an older high-water mark can
    archive near-duplicates of stories that the higher-priority source is no longer re-fetching.
  - Before, the in-cycle fuzzy dedup dropped those. `doc_key` dedup is unchanged.
- **The high-water mark read uses SQLite `julianday`.** On Postgres it returns `{}`, so the plain
  lookback is used.
- **FMP page order is assumed, not verified.**
  - No test or doc confirms that FMP's `stock_news` page 0 is newest.
  - The incremental headline fetch stops early only on a page whose timestamps never increase. A
    reversed feed keeps paging like a full fetch and loses nothing.
- **GDELT fetches can now end early.** A live-cycle fetch that would run past the cycle deadline stops
  with an INFO log instead of sleeping past it.

## Operator-side config (agents cannot edit `.env`)

- `SENTIMENT_INGESTION_LOOKBACK_DAYS=400`: 1–7 is enough now that the high-water mark makes it cheap.
- The `SENTIMENT_SOURCES` runtime-flags override includes `fmp_news`. The settings description warns
  this double-fetches what NewsCatalyst already reads.
- `SENTIMENT_LLM_VERIFICATION_PROVIDER=claude` names a provider that has been removed.

## Corrections to earlier docs

`daemon_strategy_step_network_bottleneck_2026_11.md` blamed about 55 s of forecasting time on
ARIMA/Holt-Winters refits. Measured on 2026-11-24, they take about 0.03 s per symbol. Wave 2 adds
per-phase timers to find where the forecasting step actually spends its time.

## Wave 1 live measurement (2026-11-24, daemon restarted on #1342)

| Step | Baseline 04:52 | Cycle 1 05:28 (cold) | Cycle 2 05:43 (warm) |
|---|---|---|---|
| data | 109.4 s (fundamentals expiry) | 1.7 s | 2.1 s |
| forecasting | 53.5 s | 61.0 s | 36.2 s |
| strategy | 88.9 s | 87.0 s | 61.0 s |
| run_pipeline | 163.6 s | 157.0 s | 102.1 s |

Cycle 1 still ran the first-time fetches into empty caches; cycle 2 is the steady state.

## Wave 2: forecasting, fundamentals, API servers

1. **Forecasting telemetry.** One INFO line per cycle from ForecastingStep:
   `Forecasting phases (N symbols, W workers, step wall=..s; seconds summed over workers): total= fits=
   cnn_lstm= prophet= monte_carlo= garch_sigma= tracker_read= tracker_write= tracker_commit= (n commits)
   tracker_lock_wait= (n contended)`. Measurement only.
   - A synthetic 16-symbol run with 8 workers put about 95% of the time in CNN-LSTM, and the thread pool
     gave no speedup over sequential (Keras/TF contention). Confirm with the first live line before
     acting; a separate CNN-LSTM pool or a less frequent refit is the likely follow-up.
2. **The cycle's bars stand in for the tracker's store read.** `generate_forecast(cycle_bars=)` is passed
   only by ForecastingStep, and `ForecastTracker` uses the frame only when `data_engine` tagged it as
   served by `HistoricalStore.get_bars_bulk` (`CYCLE_BARS_FROM_STORE_ATTR`), it is not a substituted
   frame, and it covers the scoring window. Otherwise the tracker reads the store as before.
3. **Fundamentals.**
   - Beta reads symbol and SPY daily closes from the store when the stored history covers the beta
     window (first bar within 7 days of the window start, last bar at most 4 days old, no gap over 5
     days, at least 60 returns). Otherwise it fetches from the network as before. `BARS_BACKFILL_DAYS`
     (504 calendar days) is shorter than the ~806-day beta window, so the network path is still common.
   - The fundamentals TTL gets a deterministic per-symbol factor in (0.5, 1.0], spreading expiries over
     several hourly cycles. The overnight gap is longer than the TTL, so the first morning cycle still
     refreshes everything.
   - Profile, shares-float and dividends use `FUNDAMENTALS_STATIC_TTL_SECONDS` (default 1 day; 0
     disables). A cached profile never supplies price or market cap: those come from the fresh quote.
4. **API servers.**
   - `metrics_api` sentiment (bars, GJR-GARCH fit, catalyst, snapshot) and `data_api` `POST /data/sync`
     run their blocking calls through `asyncio.to_thread`.
   - `compose_retrospectives_batch` fetches bars once per distinct symbol and reuses one in-memory store.
   - `shared/api_bar_cache.py`: per-(symbol, lookback, ET date) frame cache, `API_BAR_CACHE_TTL_SECONDS`
     (900), single-flight, never caches empty, stale or partial-bar frames; `POST /data/backfill/{symbol}`
     invalidates the symbol (in `data_api`'s process only).
   - `/observability/summary`: the risk-gate block log is tail-read, account history is read once, and
     the payload is cached for 10 s. `load_snapshot` is cached by (path, mtime, size, inode).

### New settings (Wave 2, all on by default)

| Setting | Default |
|---|---|
| `FUNDAMENTALS_STATIC_TTL_SECONDS` | 86400 |
| `API_BAR_CACHE_TTL_SECONDS` | 900 |

## Review round (3 reviewers: bottlenecks, bugs/maths, wiring) and fixes

Fixed in the Wave 2 PR:
- **High-water-mark archive gaps (Wave 1).** The newest-archived-doc mark plus newest-first GDELT left
  older windows unfetched forever after a truncated cycle, and quiet symbols re-fetched the whole lookback
  every cycle. GDELT now persists a fetched-through interval per (symbol, source) in the new
  `sentiment_fetch_coverage` table: it only grows over ranges fetched without a skipped window, and a later
  cycle re-requests the older gap. Written only when the archive write succeeded. Other sources keep the
  newest-doc mark.
- **Incremental headline set grew past a full fetch (Wave 1).** The merged list is now cut to the newest
  `FMP_NEWS_MAX_PAGES x FMP_NEWS_PAGE_LIMIT`, as a full fetch would return.
- **Headline full refreshes were synchronized (Wave 1).** The interval is jittered per symbol to
  0.5–1.0x `NEWS_HEADLINE_FULL_REFRESH_SECONDS`; the ET-date trigger is gone.
- **Beta window mismatch and padded 0.0 returns.** Coverage, staleness and gap checks (above); NULL closes
  are dropped before `pct_change(fill_method=None)`.
- **Per-symbol ledger batch removed.** The planned one-commit-per-symbol `ForecastTracker.batch()` held
  the tracker lock and an open SQLite write transaction from `update_actuals` through every horizon's
  compute, and rolled back scored actuals when a later horizon raised. ForecastingStep no longer opens it;
  each ledger call commits on its own as before. `batch()` itself stays (tested; savepoints per call,
  rollback under the lock) for a future narrower use. The phase line's `tracker_commit` shows whether
  commit time matters.
- **`cycle_bars` was implicit for every caller**, including the advisory path's direct-provider frame.
  Now explicit and store-tagged only (above).
- Smaller: TTL jitter widened; `FUNDAMENTALS_STATIC_TTL_SECONDS` `ge=0`; two settings filed in the wrong
  settings-UI domain; partial-bar frames no longer cached; backfill invalidation; single-flight.

Follow-ups from the review, fixed in the same PR:
- **`fmp_news` coverage.** `FMPNewsSource` now sets `reports_coverage` and implements `fetch_range`, so
  it shares GDELT's `sentiment_fetch_coverage` interval instead of the newest-doc mark. Pagination
  that ends on its own covers the whole range. A run cut by the deadline, the page cap or an FMP error
  claims only down to the oldest article it reached, and a later cycle re-requests the rest. A
  first-page failure claims nothing. A range older than `NEWS_LOOKBACK_DAYS` (which the plan doesn't
  serve) counts as covered, as GDELT's floor does.
- **`/observability/summary` cache.** It keeps up to 8 entries (expired entries dropped first, then
  the oldest), so clients on different ranges no longer evict each other. Concurrent misses for one
  key build once (single-flight; a failed build leaves no entry and the next caller retries; a waiter
  gives up after 60 s and builds itself).
- **Retrospective prefetch** reads each distinct symbol's bars on a 4-thread pool instead of serially;
  a single symbol stays inline.
- **`async_sync_now`** writes the sync cache and `DEFAULT_TICKERS` through `asyncio.to_thread`.

Still open / operator actions:
- **CNN-LSTM.** It runs in the TensorFlow subprocess pool (`cnn_lstm_process_pool.py`), and
  `CNN_LSTM_PROCESS_POOL_WORKERS` defaults to 1. That serializes every symbol's CNN-LSTM call
  behind one worker, which is why the forecasting thread pool gave no speedup. The synthetic 95%
  figure came from fits on fresh models; live cycles mostly predict on cached models (7-day
  `FORECAST_MODEL_RETRAIN_DAYS`). Read the live "Forecasting phases" line before raising the worker
  count: each worker is its own TensorFlow process, and this is a 16 GB machine.
- **Test rows in the live `forecast_errors` ledger: removed 2026-11-24 (operator OK).** `SYM0`–`SYM11`
  (6,540 rows, every forecast about 100.0, written 2026-07-10..08-19, none since the tracker-isolation
  fixture) were old test contamination; their scored rows could enter pooled forecast-skill stats. They
  were backed up as INSERT statements to
  `~/.stockpy_local/backups/forecast_errors_SYM_test_rows_2026_11_24.sql` before the delete.
