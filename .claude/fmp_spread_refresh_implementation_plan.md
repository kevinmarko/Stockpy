# Spread out the downloads (operator request 2026-12-01)

Branch `fmp-spread-refresh` (from origin/main 37f32d8d). Tier: runtime code, so a PR with the quick gate.
Operator ask: Google Trends about once a week per symbol spread over the week; Yahoo about once a day, spread;
daily bars "too much"; fix the order-rate lines.

Live evidence (Mac daemon log and DB, hourly cycles 04:00-20:00 ET weekdays, ~235 symbols): Trends 43-97 batches a day
with a 429 every cycle; Yahoo RSS fetched for every symbol every cycle (429s); ~239 FMP `historical-price-eod` calls per
cycle, nearly all "refreshing in-progress bar"; ~22 `PRE-TRADE GATE BLOCKED [max_order_rate]` lines a cycle, all in the
`agentic_queue` step.

## Changes
1. Google Trends: `GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS` 24 -> 168; rolling-hour start cap
   `ceil(universe / interval) + 1` computed in `_google_trends_hourly_cap`, counted from `trends_download_batches`
   (`TrendsStore.count_batches_since`); rate-limited terms stay due at once but respect the cap; unreadable count skips the pass.
2. Yahoo RSS: `YAHOO_RSS_MIN_REFETCH_HOURS` (24) and `YAHOO_RSS_MAX_SYMBOLS_PER_CYCLE` (20). Per-(symbol, source) fetch
   time persisted in `sentiment_fetch_coverage`; `CompositeSentimentSource` pacing hooks (`min_refetch_interval`,
   `max_symbols_per_cycle`, `fetch_checked`), `plan_cycle` for stalest-first. Failure is not recorded.
3. Daily bars: `BARS_INTRADAY_REFRESH_MINUTES` (180) in `HistoricalStore._last_bar_needs_refresh`; post-cutoff refresh never deferred.
4. Queue builder: `QUEUE_SKIPPED_CHECKS` = deferred account checks + `max_order_rate`.

## Documentation (scoped)
`docs/FMP_INTEGRATION.md` section 22; `docs/known_issues/google_trends_rate_limit_phase_lock_2026_11.md` addendum;
`docs/signals/google_trends_asvi.md`; `docs/architecture/data-layer.md` and `execution.md`. CLAUDE.md untouched (no rule, command or top-level fact changed).

## Tests
`tests/test_spread_refresh_{trends_weekly,yahoo_rss_daily,intraday_bar_refresh,queue_builder_order_rate}.py`, each proven
to fail on the old logic; three existing tests that pinned the old cadence were adjusted (see walkthrough).
