# FMP PR 4: fetch only what changes in stored bar history (walkthrough)

Plan: `.claude/fmp_pr4_bars_no_refetch_implementation_plan.md`. Reference: `docs/FMP_INTEGRATION.md` §16.
Branch `fmp-pr4-bars-no-refetch`, rebased onto `origin/main` after PR 2b (#1599) merged.

## What changed, per audit item

| Item | Verified? | Change |
|------|-----------|--------|
| A1 closed-trade hourly excursion | Yes (plus: an entry older than 30 days was sliced from a truncated window) | `data/hold_window_bars.py` (new): per-trade JSON cache of the hold's 1h bars, written once the exit's session is final, empty answers kept, per-day failure latch. `evaluation_engine.py::_maybe_fetch_intraday_hold_period` serves stored holds, never requests an entry older than `FMP_HOURLY_HISTORY_DAYS`, asks entry..today. `data/market_data.py::FMPProvider.get_intraday_bars("1h")` honours `lookback_days` (capped at 30). |
| A2 beta network leg | Yes | `_stored_daily_returns`: no window-start rule; >= 252 stored returns (`_BETA_MIN_STORED_OBS`); closes after today (ET) dropped. Network leg kept for symbols the store lacks (day-cached as before). |
| A4 readonly whole-lookback fetch + unit bug | Yes, both | `historical_store.py::_serve_readonly_with_tail` (stored rows + top-up window, drift/source checked), `_READONLY_TAIL_CACHE` (one entry per symbol, 55 min, keyed to the DB's last bar), `_bar_count_for_calendar_window` on every whole-window live fetch (readonly, DB-error fallback, fallback re-requests). |
| A5 fallback re-requests | Yes | `_FALLBACK_FRAME_CACHE` one entry per symbol with `covers_from`, kept 24 h; `_fallback_window` splices a same-vendor, agreeing top-up (`_splice_same_vendor_tail`), else re-requests (bar count). |
| A6 forward-test SPY | Yes | `_default_fetch` → `eod_bar_store.daemon_read` first (new helper: offline read, else one forced single-symbol `load_frames`, per-day refusal latch). |
| A6 dual momentum | Yes | `_provider_daily_bars` → `daemon_read` first; provider fallback memoised per ET day (`_PROVIDER_FALLBACK_CACHE`). |
| A6 train_meta_labelers | Yes | `_load_store_closes` (admitted `load_frames`), `--force`, exit 75 / 1 on refusal / partial. |
| A6 ml/training_data.py | Partly. Its own store path is fine, but its `data_engine` path calls the UNCACHED `DataEngine.fetch_technical_raw` (504 bars per ticker from FMP), which `scripts/train_lgbm.py` uses. | `train_lgbm._StoreBarsDataEngine` (admitted job, same 504-bar window), `--force`, exit 75; `training_data._bars_for_universe` re-raises `NotAdmitted` / `PartialAdmission` instead of swallowing them per symbol. `scripts/retrain_models.py` (monthly, 04:00 local, the edge of the daytime window) forces both trainers. |
| A8 TTM refetch | Yes; caveat: `ratios-ttm` carries price-dependent P/E, P/B and yield | Both TTM endpoints on `_static_payload`; `ratios-ttm` stamped with the quote price and only cached when stamped; cached copies rescaled (`_refresh_cached_ratios`); outage rule counts only FRESH TTM. |
| L ledger attribution | Yes | `requests` gains `symbol`, `from_date`, `to_date`, `caller` (in-place `ALTER TABLE`); `_fmp_get` passes them; `fmp_usage.caller_label()`. |
| Coordinator 1: `evaluate_portfolio` `fetch_technical_raw` | Not real in production: the daemon passes `ctx.tech_raw` (a dict from `fetch_technical_raw_cached`, store-backed), the retrospective composer a `{symbol: stored frame}` dict, so that branch is not taken. | None. |
| Coordinator 2: `backfill_edgar_fundamentals.py` long lookback | Not real: a write-mode `HistoricalStore` tops up only; a lookback longer than the stored history serves what is stored. | None. |

## Defaults changed (paper/research behaviour; no setting added, no real-money switch touched)

* Beta: stored-close window (>= 252 returns, <= the ~806-day window) for symbols with a year stored; today
  ~400 returns instead of ~575 network returns. Display/quality-score/tail-dependency input, not Kelly.
* TTM fundamentals cached 24 h; cached P/E, P/B, dividend yield follow the fresh quote price.
* Intraday excursion: entries older than 30 days use daily bars (previously a truncated hourly window).
* Readonly bar reads: a store holding less than the requested window serves what is stored plus the tail
  (previously, when a session had elapsed, a full live window; otherwise already only the stored rows).
* Forward-test SPY / dual momentum: bar store first; forced single-symbol top-up jobs during the day.
* `train_meta_labelers` / `train_lgbm` (incl. the PWA Models-tab launches): refused outside bulk hours
  without `--force` (exit 75); the monthly `retrain_models` forces.
* `settings.FUNDAMENTALS_STATIC_TTL_SECONDS` description now lists the TTM endpoints.

## Tests updated because they pinned old parameters

* `tests/test_evaluation_engine.py`: two intraday classes pin the bar store clock (their 2026-06 / 2026-03
  trades are older than the 30-day hourly window today).
* `tests/test_fundamentals_bottlenecks_2026_11_24.py`: TTM moved from DYNAMIC to STATIC; the window-start
  test replaced by "a year stored is used" and "< 252 goes to the network" plus a lookahead test; quote-down
  with cached TTM is now `{}`.
* `tests/test_historical_store.py`: fallback cache is one entry per symbol; re-request is a bar count.
* `tests/test_historical_store_integrity_fixes.py`: readonly asks only the tail; DB-error fallback bar count.
* `tests/test_bar_store_latest_bar_date_lookup_error.py`, `tests/test_bar_store_scale_check_backfill.py`:
  bar-count / tail-only call pins.
* `tests/test_train_lgbm.py`: the live-engine failure is patched on `_StoreBarsDataEngine`.
* `tests/test_fmp_eod_single_store_guard.py`: the two trainers join `JOB_RUNNERS`.
* `tests/_process_global_caches.py`: five new RESETTABLE caches; root `conftest.py` isolates the
  hold-window cache dir per test.

## Coordination

PR 3 edits the dividends TTL in the same `_FMP_STATIC_ENDPOINTS` block of `data/market_data.py`: this PR
changes that block by one comment sentence, two names added to the tuple and the `_static_payload_is_cacheable`
`ratios_ttm` branch.
