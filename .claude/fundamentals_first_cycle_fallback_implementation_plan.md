# Fundamentals on the day's first cycle: last-known-good fill + 3-day static TTL

Branch `fundamentals-first-cycle-fallback`. Operator decisions 2026-12-03:
(1) fill unfinished symbols from a last-known-good copy at most 4 days old;
(2) keep the static fundamentals (profile, key-metrics-ttm, ratios-ttm) for 3 days.

## Problem (live, every first cycle of an ET day: 11-27..11-30, 12-02, 12-03)

The overnight gap (last cycle 18:08, first 04:08/06:08 ET) is longer than every
fundamentals TTL, so the first cycle re-downloads all ~256 symbols. At FMP's
0.25 s request spacing that is ~770 calls / ~250 s, over
`DATA_FETCH_TASK_TIMEOUT_SECONDS` (180). `main_orchestrator._salvage_partial`
(main_orchestrator.py:331, called :562-572) then finds 180/256 = 70% <
`DATA_FETCH_PARTIAL_MIN_COVERAGE` (0.8) and returns `{}`. The cycle scores with
**0 fundamentals DTOs**: multifactor, graham_value, dividend_quality and
sector_quality_rank all contribute 0, sector is "Unknown", the dashboard fails 14
schema checks. It trades in the 04:00-09:30 pre-market paper session. Meanwhile
the advisory path on the same cycle serves 256/256 from `fundamentals_history`
(≤ `FUNDAMENTALS_REFRESH_DAYS` old), so the two paths disagree.
Nothing is fabricated today: it fails closed. The fix keeps it that way.

## Changes

### 1. Last-known-good fill on a timed-out fundamentals batch
Where: `main_orchestrator._salvage_partial` (or a helper it calls) for the
Fundamentals label only, plus a stale-OK reader next to
`data/market_data.py::_fund_disk_get`.

- On a fundamentals timeout, for every requested symbol NOT in the finished set,
  look up last-known-good:
  1. the per-symbol disk cache `LOCAL_DATA_ROOT/cache/fundamentals/<SYM>.json`
     with its TTL ignored (new stale-OK reader; full payload incl. the dividends
     Series; as-of = its `saved_at`);
  2. else `HistoricalStore` `fundamentals_history` latest row
     (`get_fundamentals_raw`/`_read_fundamentals_row`; as-of = its fetched_at /
     as_of). Note its `raw_json` stringified the dividends Series: drop that key
     rather than parse a string as data.
  Accept only when as-of is within `FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS`
  (new setting, **default 4**, ships on; 0 disables) calendar days of now (ET).
- **Strip price-bearing keys** from every filled payload (e.g. `currentPrice`,
  `regularMarketPrice`, `previousClose`, and whatever the FMP mapper turns into
  `dto.price`/`Price_Fund`), so `compile_dashboard`'s decision `Price`
  (processing_engine.py:926-928) falls back to today's `Price_Tech`. Verify by
  test that a filled symbol's decision price equals the fresh technical price.
  Market cap / dividend yield derived from an old price: document what each
  filled field means (they were already price-restamped on fresh fetch; on a
  fill they are as-of values) — keep them, tagged by the as-of, or drop if they
  would otherwise be read as today's. Decide per field and say why in the
  walkthrough.
- Tag each filled payload (e.g. `_stale_as_of: <iso>`, `_source: "disk_cache" |
  "fundamentals_history"`).
- Coverage for the 80% floor is measured on fresh ∪ filled. Below the floor →
  discard exactly as today. No last-known-good → the symbol stays absent (never
  a default, never 0).
- Only on timeout/partial: a complete batch is unchanged; a symbol that
  finished fresh always wins over a fill.

### 2. Disclosure
- `AsyncDataFetchStep` (pipeline/production_steps.py ~1338-1383): record the
  fundamentals outcome in `context_extras["data_fetch_partial"]` and
  `universe_funnel` for **both** salvaged and discarded batches: fresh count,
  filled count, oldest fill as-of, discarded flag. A discarded batch must be
  visible in `state_snapshot.json` (check `tests/test_state_snapshot_parity.py`).
- One INFO/WARNING log line: "Fundamentals: N fresh + M last-known-good (oldest
  as-of …) of T; K absent".

### 3. Static TTL 24 h → 3 days
`settings.py:1684` `FUNDAMENTALS_STATIC_TTL_SECONDS` default 86400 → 259200
(jitter still applies). Confirm `_refresh_cached_ratios` /
`_refresh_cached_profile` restamp price-dependent fields from the fresh quote on
a static-cache hit, so only quarterly fields age. Update its docstring and the
settings census if a test pins defaults.

## Not changed
`DATA_FETCH_TASK_TIMEOUT_SECONDS`, `DATA_FETCH_PARTIAL_MIN_COVERAGE`, the
advisory path, sizing, signal modules, Robinhood queue, real-money settings.

## Tests (each new behavior test fails on origin/main)
- timeout with 70% fresh + fills → batch kept, coverage ≥ 80%, fills tagged.
- fill older than 4 days → not used; symbol absent; batch discarded if coverage
  then < 80%.
- filled payload carries no price key; decision Price == Price_Tech.
- fresh beats stale for the same symbol; complete batch untouched.
- disk cache missing → fundamentals_history fallback; dividends key dropped.
- `FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS=0` → today's behavior exactly.
- disclosure fields present for salvaged and discarded batches.
- static TTL default pinned at 259200.
- Synthetic-data / abandoned-cycle gates unaffected (no new writes).

## Docs
- `docs/known_issues/fundamentals_first_cycle_timeout_2026_12.md` (new):
  symptom, cause, fix, status.
- `docs/known_issues/README.md` row (newest first).
- `docs/architecture/data-layer.md` (fundamentals cache section) and
  `docs/architecture/orchestration-entrypoints.md` (`_salvage_partial`).
- `docs/architecture/testing.md` index line for new tests.
- `.claude/fundamentals_first_cycle_fallback_{implementation_plan,task,walkthrough}.md`.
- CLAUDE.md: no rule change.

## Defaults changed (say in PR)
`FUNDAMENTALS_STATIC_TTL_SECONDS` 86400 → 259200; new
`FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS` = 4 (on). Paper-pipeline behavior: the
first cycle of a day scores with fundamentals ≤4 days old instead of none.

## Delivery
Runtime tier: targeted tests + `local_ci --profile quick`; draft PR; merge,
deploy-and-verify; then confirm the next morning's first cycle logs the fill
line and no DashboardSchema failure, and measure its FMP calls.
