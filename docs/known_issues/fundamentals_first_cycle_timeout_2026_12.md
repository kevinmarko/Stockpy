# Fundamentals missing on the day's first cycle (2026-12)

**Status: fixed in code (2026-12-03, branch `fundamentals-first-cycle-fallback`), paper pipeline.
Check after deploy: the next morning's first cycle logs the
`Fundamentals: N fresh + M last-known-good ...` line and no DashboardSchema failure; measure its
FMP calls with the `fmp-usage-measure` skill.**

## Symptom

Every first daemon cycle of an ET day (seen 2026-11-27..11-30, 12-02, 12-03) scored with **zero
fundamentals DTOs**: multifactor, graham_value, dividend_quality and sector_quality_rank all
contributed 0, sector read "Unknown", and the dashboard failed 14 schema checks. That cycle trades in
the 04:00-09:30 ET pre-market paper session. The advisory path on the same cycle served 256/256
symbols from `fundamentals_history`, so the two paths disagreed. Nothing was fabricated: the batch
failed closed.

## Cause

The overnight gap (last cycle ~18:08 ET, first ~04:08/06:08 ET) outlived every fundamentals cache
TTL, including `FUNDAMENTALS_STATIC_TTL_SECONDS` (24 h with a -50%..0 per-symbol jitter). The first
cycle therefore re-downloaded profile, key-metrics-ttm and ratios-ttm for all ~256 symbols: ~770
calls at FMP's 0.25 s spacing, ~250 s, over `DATA_FETCH_TASK_TIMEOUT_SECONDS` (180).
`main_orchestrator._salvage_partial` then found 180/256 = 70% finished, below
`DATA_FETCH_PARTIAL_MIN_COVERAGE` (0.8), and returned `{}`.

## Fix (operator decisions 2026-12-03)

1. **Last-known-good fill** (`data/fundamentals_fallback.py`, wired in
   `main_orchestrator._fundamentals_last_known_good` / `_salvage_partial(fills=)`). On a fundamentals
   timeout, every symbol that did not finish is filled from the TTL-free per-symbol disk cache, else
   the newest live `fundamentals_history` row, at most `FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS`
   (new, default 4, 0 = off) ET calendar days old. Coverage counts fresh + filled; below the floor
   the batch is still discarded. A symbol that finished (with or without data) is never filled; a
   symbol with no young-enough copy stays absent.
   - Price keys are removed, so the decision `Price` is today's technical close.
   - `trailingPE`, `priceToBook`, `marketCap` (proportional to price) and `dividendYield` (inverse)
     are restamped to the cycle's close, or NaN when there is no as-of price, no close, or the price
     moved more than 25% (likely a split).
   - Per-share fields (EPS, book value, and the dividend per-share keys a copy carries) are kept as of
     the copy only while the restamp works; when it gives up they are NaN too, and a disk copy's dividend
     history is emptied (batch review 17 br007: after a split they sit on the old per-share basis).
   - Filing-driven fields (margins, ROE, debt/equity, payout, beta, sector, dividend
     history from the disk cache) are kept as of the copy. `fundamentals_history`'s dividends are a
     string there and are dropped (growth "not measured").
   - Each fill is tagged `_stale_as_of`, `_stale_source`, `_stale_price_basis`.
2. **Disclosure.** `AsyncDataFetchStep` writes the fundamentals outcome, salvaged or discarded
   (fresh, filled, oldest fill as-of, `discarded`), to `context_extras["data_fetch_fundamentals"]` and
   `universe_funnel["fundamentals_fetch"]`, which `state_snapshot.json` carries.
3. **Static TTL 24 h → 3 days** (`FUNDAMENTALS_STATIC_TTL_SECONDS` = 259200). A cached profile's price
   is dropped and its market cap comes from the fresh quote; a cached ratios-ttm payload's P/E, P/B and
   yield are rescaled to the fresh quote; key-metrics-ttm supplies only ROE. So only quarterly fields
   age with the longer TTL.

Unchanged: `DATA_FETCH_TASK_TIMEOUT_SECONDS`, `DATA_FETCH_PARTIAL_MIN_COVERAGE`, sizing, signal modules.
The advisory path and the Robinhood queue are not unchanged in effect (batch review 17 br008; the PR text
said the queue was unchanged): the advisory overlay that builds the queue scores from the same dashboard
rows, so on a timed-out first cycle it also uses restamped fundamentals at most 4 days old instead of none. The fill needs `DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT` on
(the live deployment's setting); with it off a timed-out batch is still `{}`.

Tests: `tests/test_fundamentals_first_cycle_fallback.py`. Walkthrough:
`.claude/fundamentals_first_cycle_fallback_walkthrough.md`.
