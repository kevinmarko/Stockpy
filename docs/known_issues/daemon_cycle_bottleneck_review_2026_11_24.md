# Daemon cycle bottleneck review (2026-11-24)

**Status:**
- Wave 1 (sentiment ingest, news headlines, sector heat, attention) is fixed. The live before/after
  timing is still to be measured.
- Wave 2 (forecasting, fundamentals, API servers) is pending.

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

## Wave 2 (pending)

- Forecasting: per-phase timers, one ledger commit per symbol, pass the cycle's bars to `update_actuals`.
- Fundamentals: beta from stored bars, staggered TTL expiry, a longer TTL for static endpoints.
- APIs: move blocking calls off the event loop, remove the retrospective N+1 queries, cache the
  observability summary and snapshot.
