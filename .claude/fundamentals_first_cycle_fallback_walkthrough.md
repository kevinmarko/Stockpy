# Fundamentals first-cycle fallback — walkthrough

Branch `fundamentals-first-cycle-fallback` from `origin/main` 0fbb7c00. Plan:
`.claude/fundamentals_first_cycle_fallback_implementation_plan.md`. Known issue:
`docs/known_issues/fundamentals_first_cycle_timeout_2026_12.md`.

## What changed

| File | Change |
|------|--------|
| `data/fundamentals_fallback.py` (new) | `last_known_good_fills(symbols, max_age_days, tech_raw, now_utc)`: disk cache (TTL ignored) first, else newest live `fundamentals_history` row; ET calendar-day age rule; strips price keys; restamps or NaNs the price-dependent fields; tags `_stale_as_of` / `_stale_source` / `_stale_price_basis`. Read-only, never raises. |
| `data/market_data.py` | `fund_disk_get_last_known_good(symbol)` -> `(payload, saved_at)` with no TTL (future `saved_at` or empty payload = miss). Static-TTL comments/docstring updated for 3 days. |
| `data/historical_store.py` | `latest_live_fundamentals_raw(symbols, fetched_since_utc)`: one query for the whole list, newest row per symbol by `fetched_at`, skips `edgar` / `audit_injection` rows and unparsable `raw_json`. |
| `main_orchestrator.py` | `fetch_all_data_async` settles the technical batch before the fundamentals batch (the fill restamps to this cycle's closes). New `_fundamentals_last_known_good` (closes the sink, reads fills for unfinished symbols in a worker thread bounded by `_LKG_FILL_TIMEOUT_SECONDS` = 30 s). `_salvage_partial(..., fills=)` merges fills for symbols that never finished, measures coverage on fresh + filled, adds the report fields and the `Fundamentals: N fresh + M last-known-good (...) of T; K absent` line. `fills=None` is byte-identical to before. |
| `pipeline/production_steps.py` | `AsyncDataFetchStep` writes the Fundamentals entry (salvaged or discarded, plus `fresh`, `filled`, `discarded`) to `context_extras["data_fetch_fundamentals"]` and `universe_funnel["fundamentals_fetch"]` (already serialized whole into `state_snapshot.json`, so no parity change). `data_fetch_partial` keeps meaning "salvaged batches" only, because its presence skips the freshness stamp. |
| `settings.py` | `FUNDAMENTALS_STATIC_TTL_SECONDS` 86400 -> 259200; new `FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS` = 4 (ge 0, le 30). |
| `shared/env_io.py`, `pilots/settings_domains.py` | The new key in `ALLOWED_KEYS` and the "Market Data/DB" domain. |
| Tests | `tests/test_fundamentals_first_cycle_fallback.py` (21 tests). |
| Docs | known issue + README row, `docs/architecture/{data-layer,orchestration-entrypoints,testing}.md`, `docs/FMP_INTEGRATION.md` TTL mentions. |

## Departures from the plan, and why

- **Restamp instead of keep-or-drop for price-dependent fields.** The plan offered "keep as an as-of value"
  or "drop". Keeping a days-old P/E or yield next to today's price mixes two price bases inside one
  cross-sectional z-score; dropping loses the value factor for every filled symbol. The live path already
  solves the same problem for a cached ratios-ttm payload (rescale by `fresh / stamped`, drop past a 25%
  move), so the fill applies the same rule against the cycle's own technical close. That needs the
  technical batch first, which is why `fetch_all_data_async` now settles it before fundamentals.
- **NaN, not removal, for dropped price-dependent fields.** `ProcessingEngine.calculate_fundamental_metrics`
  overlays `fundamentals_history` values with `info.setdefault(...)`; a removed key would be refilled
  from a stored row on its own (stale) price basis. A present NaN blocks that.
- **Disclosure key.** The plan said `data_fetch_partial` for both outcomes. That key's presence means "a
  partial batch was kept", and the step uses the salvaged set to skip the freshness stamp. A discarded
  batch is recorded under a new key (`data_fetch_fundamentals` / `fundamentals_fetch`) instead, with
  `discarded: true`, so neither meaning shifts.
- **History reader.** The plan named `get_fundamentals_raw` / `_read_fundamentals_row`. Both are per
  symbol, and `get_fundamentals_raw` calls the provider when the row is stale (a network fetch in a
  timeout path). A new batched, read-only `latest_live_fundamentals_raw` does one query and skips
  point-in-time `edgar` rows, whose `raw_json` is not a provider `info` dict and whose `as_of` is a
  filing date.
- **Age basis.** The disk cache's `saved_at` and history's `fetched_at` (the real fetch instant), not
  `as_of` (a UTC date), compared as ET calendar dates: "at most 4 days" = the copy's ET date is at most
  4 days before today's ET date.
- **Fill needs the salvage path.** It runs only with `DATA_FETCH_KEEP_PARTIAL_ON_TIMEOUT` on (a sink
  says which symbols finished); with it off a timed-out batch is still `{}`. The live deployment runs
  with it on (the 70% < 80% log line only exists on that path).
- **No-data symbols are not filled.** A symbol that finished with nothing (every source failed) drops
  out of a complete batch too, so it is not filled either ("a complete batch is unchanged").
- **All-fill batch.** `not kept` used to discard a batch with zero fresh symbols; now `not (kept or
  filled)`. A 04:00 FMP outage with every symbol filled from copies at most 4 days old is kept, and the
  report says `kept: 0`.

## Per-field decisions for a filled payload

| Field(s) | Decision | Why |
|---|---|---|
| `currentPrice`, `previousClose`, `regularMarketPrice` and yfinance siblings (`open`, `bid`, `ask`, `dayHigh`, ...) | **Removed** | The decision `Price` must be today's: `compile_dashboard` then uses `Price_Tech`. Test: a fill's `Price_Fund` is NaN and `Price == Price_Tech`. |
| `trailingPE`, `priceToBook`, `marketCap` | **Restamped** x `today_close / as_of_price`; NaN without an as-of price, without a close, or on a >25% move | Proportional to price; same rule as the live cached-ratios path. Market cap feeds `log_market_cap` (size factor). |
| `dividendYield` | **Restamped** / factor; NaN as above | Inversely proportional to price (dividend_quality threshold, DPS). |
| `trailingEps`, `bookValue` (and `forwardEps`, `dividendRate`, `trailingAnnualDividendRate`, `lastDividendValue` when the copy has them) | **Kept as of the copy when the restamp worked; NaN when it gave up** (price basis `dropped`: no as-of price or close, or a >25% move) | Batch review 17 br007: per-share values are on the copy's basis, so after a split graham_value would score old EPS/book against the new price. Present-as-NaN so the `fundamentals_history` overlay (`info.setdefault`) cannot refill them. |
| `payoutRatio`, `returnOnEquity`, margins, `debtToEquity`, `currentRatio`, `beta`, `sector`, `shortName` | **Kept as of the copy** | Change on filings (or slowly, beta), not with the price; at most 4 days old. |
| Dividend history | Disk cache: **kept** (real Series) while the price basis is restamped, **empty** when it is `dropped` (per-share history on an unknown basis, br17-007). `fundamentals_history`: **dropped** (empty Series -> growth NaN) | History's `raw_json` stringified the Series; parsing a string as data would fabricate. |
| `_dividends_series`, `_stockpyQuotePrice` | **Removed from `info`** | Internal plumbing. |

Side effect, accepted: with no price on the fundamentals side, a filled symbol's price-based
fundamentals display columns (Graham-vs-price bump, Gordon fair value, DPH) are NaN for that cycle;
signals read the dashboard's decision `Price`.

## Static TTL 3 days: what ages

`FMPProvider.get_fundamentals` on a static-cache hit: `_refresh_cached_profile` drops `price` and takes
`marketCap` from the fresh quote; `_refresh_cached_ratios` rescales P/E, P/B and yield to the fresh quote
(or drops them past 25% / without a stamp); key-metrics-ttm supplies only `returnOnEquityTTM`. So only
filing-driven fields are up to 3 days (x jitter 0.5-1.0) old. Dividends keep their own 7-day TTL.

## Verification

- **Fail-before:** the new test file run against `origin/main` sources (a detached origin/main worktree
  with only the test file copied in, plus a harness-only shim for the missing module/setting so each test
  reports separately): 19 failed, 2 passed. The 2 that pass on main are invariance guards by design
  (`test_complete_batch_is_untouched`, `test_zero_days_keeps_pre_fill_behavior_exactly`).
- **Pass-after:** 21 passed.
- **Targeted suite** (`-m "not network" -n 4`; the 235 files are the listed globs plus every test importing
  `main_orchestrator`, `data.market_data`, `data.historical_store`, `pipeline.production_steps`):
  7659 passed, 4 skipped, 0 failed.
- **`scripts/local_ci.py --profile quick`:** lint PASS, webapp-typecheck PASS, webapp-test PASS,
  webapp-build PASS, bandit PASS, ml-audit / ml-lookahead SKIPPED (no watched path changed).

## Defaults changed

- `FUNDAMENTALS_STATIC_TTL_SECONDS`: 86400 -> 259200.
- New `FUNDAMENTALS_STALE_FALLBACK_MAX_DAYS` = 4 (on; 0 = off).
- Paper behavior: the day's first cycle scores with fundamentals at most 4 days old (restamped) instead
  of none.
