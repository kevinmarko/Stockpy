# FMP PR 4: stop re-downloading bar history that does not change (implementation plan)

Branch `fmp-pr4-bars-no-refetch`, built on PR 2b (`fmp-pr2b-eod-bar-store`, the incremental EOD bar
store `data/eod_bar_store.py`). Operator principle: once history is stored, fetch only what changes.
FMP is capped at 20 GB / 30 days and metered per response (`data/fmp_usage.py`).

Live context: `EXCURSION_INTRADAY_ENABLED=true`, `USE_DUAL_MOMENTUM_OVERLAY=true`,
`BARS_BACKFILL_DAYS=400`, ~218 daemon symbols, hourly cycles 04:00-20:00 ET. Measured per cycle:
`historical-chart/1hour` 30 calls / 0.56 MB, daily EOD 19 calls / 1.28 MB (~68 KB a call, i.e. wide
windows, not ~1-2 KB top-ups).

Line numbers below are on this branch (PR 2b), which is ~13 lines off origin/main in `data/market_data.py`.

## Findings, verified against the code

| Item | Audit claim | Verified? |
|------|-------------|-----------|
| A1 | `EvaluationEngine._maybe_fetch_intraday_hold_period` (`evaluation_engine.py:81-125`) asks the trailing 30 days of 1h bars every cycle for each symbol whose latest trade is CLOSED (`pipeline/advisory_inputs.py:1419,1466`), via `FMPProvider.get_intraday_bars("1h")` (`data/market_data.py:1460-1475`, always `today-30d..today`). | Yes. Also found: an entry older than 30 days is sliced from a TRUNCATED window (the first hourly bar is not the entry bar), so the "fill inside the first bar" check can pass on the wrong bar. |
| A2 | Beta network leg (`market_data.py:1499-1520`, 806 calendar days) runs for every symbol because `_stored_daily_returns` (`:1545-1617`) needs stored bars back to `today-806+7`, which never happens at `BARS_BACKFILL_DAYS=400`. | Yes (the docstring even says so). The per-ET-day `_BETA_DAY_CACHE` bounds it to ~2x a day per symbol (pre/post cutoff), still two ~806-day windows per symbol per fundamentals miss. |
| A4 | Readonly `HistoricalStore` live-fetches the whole lookback when a session elapsed (`data/historical_store.py:4818-4836`), and `_live_fetch` (`:5476-5510`) passes CALENDAR days as a BAR count (FMP then asks `ceil(bars*1.45)` calendar days: 1.45x too wide). | Yes, both. No cache beyond CompositeProvider's 300 s `_BarsCache` keyed per lookback. |
| A5 | `_serve_substituted_bars` (`:5053`) / `_serve_unstored_fallback` (`:5104`) re-request the full window per affected symbol every 55 min. | Yes (the 55-min `_FALLBACK_FRAME_CACHE` is per `(symbol, lookback)`). |
| A6 | `execution/forward_test_sleeves.py:525` (SPY 1200 bars once per session, lost on restart), `allocators/dual_momentum.py:62` via `get_daily_bars_between` (VEU/BIL 432 days every cycle, uncached), `scripts/train_meta_labelers.py:200` (10-year windows, no admission), `ml/training_data.py:155`. | Yes for the first three. **`ml/training_data.py` is wrong**: it reads `HistoricalStore.get_bars` (write mode, top-ups only) or `DataEngine.fetch_technical_raw` (which goes through `HistoricalStore.get_bars_bulk`), so it never pulls a 10-year window. No change there. |
| A8 | `key-metrics-ttm` / `ratios-ttm` (`market_data.py:1707-1708`) refetched on every fundamentals miss. | Yes. Caveat: `ratios-ttm` also carries PRICE-dependent ratios (P/E, P/B, dividend yield) that `map_fundamentals` uses, so a plain 24 h cache would serve a day-old P/E. Handled below. |
| L | Ledger rows cannot tell a top-up from a wide pull. | Yes: `requests` has no symbol/window/caller. |

## Design per item

### L. Ledger attribution (`data/fmp_usage.py`, `data/fmp_client.py`)
* `_SCHEMA` gains nullable `symbol`, `from_date`, `to_date`, `caller` on `requests`. Migration in
  `_connect` (first connection per process and path): `PRAGMA table_info(requests)`, then
  `ALTER TABLE requests ADD COLUMN ...` for each missing column (O(1) in SQLite, existing rows read NULL).
  A concurrent process adding the same column first ("duplicate column name") is ignored.
* `record(...)` takes `symbol`, `from_date`, `to_date`, `caller` keywords (all optional).
  `_fmp_get` passes `params["symbol"]`, `params["from"]`, `params["to"]` and a caller label.
* Caller label: `fmp_usage.caller_label()`: walks at most 25 frames up from `_fmp_get`, skipping the
  FMP plumbing modules (`data.fmp_client`, `data.fmp_usage`, `data.market_data`,
  `data.historical_store`, `data.eod_bar_store`, threading/concurrent/asyncio), returns
  `module:function` of the first other frame, else the first non-client frame. A few microseconds per
  request; any error gives `None`. Never fails a request (the existing `record` try/except covers it).

### A8. TTM endpoints on the 24 h static cache (`data/market_data.py`)
* `get_fundamentals` reads `key_metrics_ttm` and `ratios_ttm` through `_static_payload` (same
  `FUNDAMENTALS_STATIC_TTL_SECONDS`, default 24 h, same jitter, memory + disk).
* `ratios-ttm` is stamped at fetch time with the fresh quote's price (private key
  `_stockpyQuotePrice`). On a CACHED hit, `_refresh_cached_ratios(ratios, quote)` rescales the three
  price-dependent fields by `fresh_price / stamped_price` (P/E and P/B multiply, dividend yield divides);
  with no stamped price or no finite fresh price they are dropped (NaN, CONSTRAINT #4), never served
  day-old. `key-metrics-ttm`: only `returnOnEquityTTM` is used (not price-dependent).
* Outage check (audit w336): `{}` (fallback chain) when the quote failed and no TTM payload was
  FRESHLY fetched; a cached TTM payload alone is not fresh FMP data.
* `_FMP_STATIC_ENDPOINTS` gets the two names. **PR 3 touches this same tuple/comment (dividends TTL)**:
  my edit there is a two-name tuple addition plus one comment line, nothing else.

### A2. Beta from stored closes (`data/market_data.py`)
* `_stored_daily_returns` no longer requires the store to reach back to the ~806-calendar-day window
  start. It uses the stored closes dated on/before today (a future-dated row is never read), the last
  `BETA_LOOKBACK_DAYS + 1` closes at most, and serves them when there are at least
  `_BETA_MIN_STORED_OBS = 252` returns (one year of daily returns, the usual minimum for a daily beta),
  the last bar is recent and the used window has no hole. Recency/gap/NaN rules unchanged.
* Fewer than 252 stored returns (a symbol not in `price_bars`, or a young listing): the existing network
  leg runs, still cached per symbol per ET day in `_BETA_DAY_CACHE` (one bounded fetch per day, unchanged).
  Chosen over "persist a fetched head into `price_bars`" because FMPProvider holds a READONLY store
  (API processes), and splicing a back-extension into `price_bars` needs the drift machinery of a write
  store; the daemon's universe symbols all have >= 400 stored bars, so they never reach the network.
* Numeric change (Defaults changed): for universe symbols the beta window is the stored span capped at
  `BETA_LOOKBACK_DAYS` (504) returns, today ~400 (it grows to 504 as `price_bars` accumulates), instead of
  the network's ~806-calendar-day window. Lookahead-free: perturbation test mutates a stored future-dated
  row and rows after the as-of date and proves beta unchanged.

### A1. Closed trades' hourly excursion fetched once (`evaluation_engine.py`, new `data/hold_window_bars.py`)
* New small module `data/hold_window_bars.py`: a per-trade disk cache of the hourly bars of a CLOSED
  hold window under `LOCAL_DATA_ROOT/cache/hold_window_bars_1h/` (one JSON per
  `(symbol, entry_ts, exit_ts)`, atomic write). Root `conftest.py` already redirects `LOCAL_DATA_ROOT`
  for every test. Not a DB, so no `db_config` entry.
* `_maybe_fetch_intraday_hold_period`:
  1. flag/inputs check (unchanged);
  2. entry older than `HOURLY_HISTORY_DAYS = 30` calendar days (the vendor window the code already asks
     for) and nothing stored -> `None` (daily bars), no fetch: "unavailable", never refetched;
  3. stored hold-window bars -> served, no fetch;
  4. otherwise one fetch with `lookback_days` covering entry..today (FMPProvider now honours
     `lookback_days` for `1h`, capped at 30 days, instead of always 30 days); the slice entry..exit is
     persisted only when the hold is FINAL (exit's ET date has passed, or now >= 16:30 ET on that day),
     so an in-progress hour is never frozen;
  5. a failed fetch is latched for the rest of the ET day per trade (process-global
     `_HOLD_FETCH_FAILED`, RESETTABLE), so an outage costs one attempt per trade per day.
* `FMPProvider.get_intraday_bars("1h")`: `from = today - min(30, max(1, lookback_days))` days.

### A4. Readonly store serves stored bars plus at most the missing tail (`data/historical_store.py`)
* New `_bar_count_for_calendar_window(lookback_days)`: NYSE sessions in the calendar window + 2, the
  bar count providers expect. `get_bars`' DB-error fallback, the readonly paths and the
  substitute/fallback re-requests pass it instead of calendar days (the 1.45x unit bug).
* Readonly, history stored, top-up due: fetch only the top-up window (`fetch_days`, as the write path
  does), run the same `_adjustment_drift` check (a read), then serve stored rows + tail rows dated
  after the last stored bar. A drifted, substituted or non-primary tail is never spliced onto stored
  FMP rows: the whole window is fetched (correct unit) and served alone, as before.
* One per-symbol in-process cache, `_READONLY_TAIL_CACHE` (RESETTABLE):
  `symbol -> (stored_at, db_last_bar, kind, frame, covers_from)`. `kind="tail"` rows are merged onto a
  fresh DB read for ANY lookback; `kind="whole"` frames serve any lookback whose cutoff is not before
  `covers_from`. Valid for `_FALLBACK_FRAME_CACHE_TTL_SECONDS` (55 min) and only while the DB's last bar
  is unchanged (a daemon top-up invalidates it). Cold readonly symbols (no rows) use `kind="whole"`.

### A5. Unstored fallback frames: re-request only the missing tail
* `_FALLBACK_FRAME_CACHE` becomes per symbol (one entry, widest window, `covers_from`), with the 55-min
  "serve without any call" freshness unchanged. Entries are kept up to `_FALLBACK_FRAME_REUSE_SECONDS`
  (24 h) for reuse: when the store's own small request (`raw_df`) comes back as a substitute/fallback of
  the SAME vendor, its rows are spliced onto the kept frame after an overlap check (Close within
  `_ADJUSTMENT_DRIFT_TOLERANCE` on every common date). Same last bar -> the kept frame is served as is.
  No overlap, a mismatch, another vendor, or a window the kept frame does not cover -> the full window
  is re-requested (correct bar count), as today. Function signatures of the cache helpers are kept.

### A6. Callers that bypassed the stores
* New `eod_bar_store.daemon_read(name, symbol, start, end, *, variant)`: an offline read when the store
  already covers `[start, last final session]`; otherwise ONE forced single-symbol `load_frames` top-up
  (admission still checks the budget; `force` lifts only the bulk-hours rule), then the read. A refusal
  or failure is latched per `(name, symbol)` for the ET day (`_DAEMON_READ_FAILED`, RESETTABLE) so it is
  not retried (and not re-logged) every cycle. Store disabled -> `None`. Never raises.
* `execution/forward_test_sleeves.py::_default_fetch`: `daemon_read("forward_test_sleeves", "SPY", ...)`
  first (the lab already keeps SPY in the store); the provider fetch only when the store cannot serve
  `MIN_HISTORY_BARS`. The per-session `_TOPUP_CACHE` stays.
* `allocators/dual_momentum.py::_provider_daily_bars`: `daemon_read("dual_momentum", ticker, ...)`
  first; the provider (`get_daily_bars_between`) only when the store cannot serve, memoised per
  `(ticker, start, end, ET date)` in `_PROVIDER_FALLBACK_CACHE` (RESETTABLE). The decision already cuts
  at `as_of - 1 BDay`, so serving final closes only changes no decision.
* `scripts/train_meta_labelers.py::_build_price_panel`: one admitted job,
  `eod_bar_store.load_frames("train_meta_labelers", universe, variant, start, end, force=...)`;
  `NotAdmitted` (exit 75) on a whole refusal, `PartialAdmission` on a prefix, as the forecast backfill
  does. New `--force` flag. A symbol the store has no bars for keeps the existing per-symbol synthetic
  fallback (unchanged; flagged as an open question). Added to the single-store guard's `JOB_RUNNERS`.
* `ml/training_data.py`: **amended during the build**: the finding is partly right. Its own store path
  is fine, but its `data_engine` path calls the uncached `DataEngine.fetch_technical_raw` (504 bars per
  ticker from FMP), which `scripts/train_lgbm.py` passes. Fix: `train_lgbm._StoreBarsDataEngine` (one
  admitted `load_frames` job, same window), `--force`, exit 75; `_bars_for_universe` re-raises a refusal;
  `scripts/retrain_models.py` forces both trainers (its launchd run is at 04:00 local).

## Defaults changed (for the PR)
* Beta: stored-close window (<= `BETA_LOOKBACK_DAYS` returns, >= 252) instead of a ~806-calendar-day
  FMP window for symbols with >= 252 stored returns.
* `ratios-ttm` / `key-metrics-ttm` cached for `FUNDAMENTALS_STATIC_TTL_SECONDS` (24 h); cached P/E, P/B,
  dividend yield rescaled to the fresh quote price (dropped when that is impossible).
* Intraday excursion: closed trades' hourly hold bars fetched once and kept; entries older than 30 days
  use daily bars (previously: a truncated hourly window).
* Readonly bar reads: tail-only top-ups and a 55-min per-symbol cache; whole-window fallbacks request
  the right bar count.
* Dual momentum / forward-test SPY: FMP bar store first (forced single-symbol top-up jobs in daytime).
* `train_meta_labelers`: an admitted job; refused outside bulk hours unless `--force`.
No setting is added.

## Tests (new files, project-scoped names)
* `tests/test_fmp_pr4_ledger_attribution.py` (L): columns written from params; migration on an old-schema
  ledger; a ledger error never fails a request; caller label.
* `tests/test_fmp_pr4_ttm_static_cache.py` (A8): second call within 24 h makes no TTM call; cached P/E
  rescaled; dropped without a stamp; outage check.
* `tests/test_fmp_pr4_beta_stored.py` (A2): counting fake `historical_eod`: zero calls with >= 252 stored
  returns; one call (then day-cached) below; perturbation (future row / rows after as-of) test.
* `tests/test_fmp_pr4_hold_window_bars.py` (A1): second cycle makes no 1h call; old entry makes none;
  unfinished hold not persisted; failure latched for the day.
* `tests/test_fmp_pr4_readonly_tail.py` (A4/A5): readonly top-up asks only the tail bar count; second
  call no fetch; unit fix; fallback tail splice and same-last-bar reuse.
* `tests/test_fmp_pr4_daemon_history_reads.py` (A6): store-covered read makes zero calls; behind store
  one forced top-up job; latch; forward-test and dual-momentum wiring; trainer job wiring and exit 75.
* Existing tests updated where they pinned old params (listed in the walkthrough).
* `tests/_process_global_caches.py` registers the new caches.

## Documentation
`docs/FMP_INTEGRATION.md` (new section), `docs/architecture/data-layer.md`,
`docs/architecture/testing.md`, `docs/architecture/signal-engines.md` (beta in sizing/risk inputs),
`.claude/fmp_pr4_bars_no_refetch_walkthrough.md`. CLAUDE.md unchanged unless a rule changes.

## Verification
Targeted `pytest -n 4` for every touched module's tests plus `test_process_global_cache_isolation`,
`test_store_isolation_contract`, `test_feature_flags_registry`, `test_measure_settings_census`,
`test_agent_docs_sync`, `test_fmp_eod_single_store_guard`; ruff genuine-bug rules on touched files.
No full suite.
