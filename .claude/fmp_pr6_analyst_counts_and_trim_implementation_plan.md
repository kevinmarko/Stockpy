# FMP PR 6: keep analyst grade counts, one earnings download per symbol, trim dividends, inventory

Planning only. Line numbers are `origin/main` at `aa207240` (after #1603). Repo artifact names on the
branch: `.claude/fmp_pr6_analyst_counts_and_trim_{implementation_plan,task,walkthrough}.md`.
Tier: "Everything else" (pipeline/execution-adjacent runtime), so this plan is reviewed before code.

Operator principle applied: once history is stored, download only what changed; never download the same
data twice; remove downloads nothing uses.

## 0. Corrections to the brief, from the live ledger (read-only query on the Mac, `~/.stockpy_local/fmp_usage/ledger.db`)

* The ledger holds only **2026-12-01 12:38 to 16:33 UTC (about 4 hours, 6,308 rows)**. The "per week" figures
  (earnings 484 calls / 9.63 MB, dividends 265 / 5.67 MB) are really this 4-hour window, which spans **five
  daemon restarts** (pids 24215, 27366, 28217, 29003, 31988). Steady-state per-day numbers below are my
  estimates from the cadence code, labelled as estimates.
* Earnings today by process: 217 calls in pid 24215 (12:44) and 217 in pid 27366 (14:15), both with NULL
  `caller` (pre-PR 4 code, cold in-memory cache after restart). After PR 3 code (pid 29003): 10 calls.
  After the 16:08 restart (pid 31988): **40 calls = 20 symbols x exactly 2** (16:17:29-16:18:14, then
  16:18:40-16:18:46, identical byte sizes per symbol, 0.2 to 34 KB). That is the double pull to fix (B1).
* Average earnings payload 20.9 KB; PGR is 33.9 KB for 166 stored rows, so about 205 bytes a row.
* `analyst_history` today: 242 symbols stamped 2026-12-01 (32 `fmp-no-data` sentinels), 4,721 rows since
  2026-08-12. Analyst calls are about 110 bytes each, so part A is about data, not bytes.

## A. Keep raw grade counts and the consensus label (zero extra downloads)

### Decision: (i) nullable columns on `analyst_history`, not (ii) a second daemon write

Why (i):
1. The daemon already holds the payload: `fetch_analyst_snapshot` (`data/fmp_feeds_company.py:107`) calls
   `fmp_client.grades_summary` and `_derive_grade_score(record)` reads `strongBuy/buy/hold/sell/strongSell`
   (`:83`, `_GRADE_COUNT_FIELDS` at `:104`) then throws the record away. Keeping the six fields is a few
   lines in the function already running, under the existing 24 h gate (`_apply_fmp_analyst`,
   `pipeline/production_steps.py:2778`, gate on `latest_analyst_as_of`), so cadence and request count are
   provably unchanged.
2. One writer, one table, one cadence gate, one failure policy (CONSTRAINT #6 `upsert_analyst_snapshot`
   returns 0 on failure; the "fmp-no-data" sentinel logic at `production_steps.py:2873-2893` is untouched).
   (ii) would make the pipeline import SQLAlchemy `AnalystRevisionStore`, create a second cadence gate
   (`latest_settled_observed_at`) over the same payload, and store each observation twice.
3. Granularity is already daily: the gate allows one fetch per UTC day per symbol, and `INSERT OR REPLACE`
   on `(symbol, as_of)` loses nothing the daemon would otherwise have.
Cost of (i): `analyst_history` has no per-leg status/reason (a failed leg is NULL columns) and no sub-day
history. The report adapter (below) derives leg status from NULLs and labels it.

### Changes
1. `data/fmp_feeds_company.py::fetch_analyst_snapshot`: also return `grade_strong_buy, grade_buy,
   grade_hold, grade_sell, grade_strong_sell` (non-negative integers, else `None`; a new `_safe_count`
   mirroring `analyst_revisions._count`) and `grade_consensus` (FMP's `consensus` string, stripped, <= 40
   chars, else `None`), taken from the SAME `record` the score is derived from. Include them in the "all
   `None` means `{}`" test. No new request.
2. `data/historical_store.py`:
   * add the six columns to `_ANALYST_HISTORY_DDL` (`:594`) for fresh DBs;
   * `_migrate_add_analyst_grade_columns(conn)` beside `_migrate_add_report_date_column` (`:1210`): the
     existing idempotent `PRAGMA table_info` + `ALTER TABLE ... ADD COLUMN` pattern, called from
     `_ensure_tables` after `:1143`. Never raises. No `CURRENT_SCHEMA_VERSION` bump (additive, per the
     constant's own comment).
   * `upsert_analyst_snapshot` (`:3292`): six new keyword args defaulting to `None`; INSERT lists them.
   * `get_analyst_snapshot` (`:3353`) is **left unchanged** (explicit 7-column SELECT). A read-only
     reader opened on a DB the daemon has not migrated yet must not start returning `{}` for the dashboard.
   * new `get_analyst_grade_history(symbol, *, as_of=None, limit=None) -> List[dict]`: `PRAGMA
     table_info` first, returns `[]` when the columns are absent or on any error; rows carry `as_of`,
     `fetched_at`, targets, `grade_score`, counts, label, `source`; ordered `as_of ASC`; `as_of` filter is
     `<=` (point-in-time).
3. `pipeline/production_steps.py:2857`: pass the six values through. The failed-fetch sentinel path
   (`:2885`) is unchanged.
4. Point-in-time honesty: nothing is backdated. `as_of` is our UTC observation date and `fetched_at` our
   wall-clock write time (`_now_utc_iso`); the revision adapter uses `fetched_at` as `observed_at`. Rows
   written before the columns exist stay NULL for counts (never inferred from `grade_score`). Add a
   sentence to the DDL comment (`:569-592`) saying the counts follow the same forward-archive rule. The
   "no promotion into `signals/` or `dto_models.py` until a forward archive exists" rule stays; it is
   pinned by a new source-text guard test (below).

### `data/analyst_revisions.py`: no re-download of what the daemon stored
* `take_snapshots` (`:322`): before `fetch_snapshot`, ask `HistoricalStore(readonly=True).get_analyst_snapshot
  (sym)`. Skip with `{"status": "skipped_daemon_recent", "daemon_as_of", "daemon_fetched_at",
  "has_grade_counts"}` when the newest row is `source == "fmp"` and either its `as_of` is today's UTC date
  (the daemon will not fetch again until the next UTC day, so any CLI fetch today is a double pull) or its
  `fetched_at` is within `--min-interval-hours` (default 20, unchanged). A daemon row without counts
  (written earlier today, before the migration) still skips: one day of missing counts beats a second
  download. `--force` still downloads and is documented as the explicit double-pull override. A read error
  falls through to the old path (CONSTRAINT #6). The CLI exit rule counts `skipped_daemon_recent` as usable
  (same as `skipped_recent`).
* `snapshot` is now only for symbols outside the daemon's dashboard universe plus `--force`. Update the
  module docstring (`:1-52`, "Relationship to analyst_history") and the CLI help.
* `report` (`:426`, `main` `:514-601`): read history from BOTH stores through one adapter
  `_merged_history(store, sym, as_of)`: revision-store rows plus daemon rows converted by
  `_daemon_row_to_observation(row)` (`observed_at = fetched_at` as UTC ISO; target leg `ok` iff any target
  field non-NULL; grades leg `ok` iff all five counts non-NULL, else `unavailable` with reason
  `daemon_row_predates_grade_columns` or `daemon_row_leg_missing`; `source == "fmp-no-data"` rows are
  `empty`). When both stores hold a settled observation of the same symbol on the same UTC date, keep the
  revision-store row. Every row is filtered `observed_at <= as_of`. Default symbols = union of
  `store.symbols()` and daemon symbols with counts; `main`'s early "insufficient_history" exits (`:566-586`)
  must not fire when only the daemon side has data. No revision is reported from one snapshot (unchanged).
  The report's `source` string names both origins.

### Tests (all new, `tests/test_fmp_pr6_analyst_grade_counts.py`; each fails on `origin/main`)
1. `fetch_analyst_snapshot` returns the five counts and label from a mocked `/grades-consensus` record and
   makes exactly one `price_target_consensus` and one `grades_summary` call; a missing count is `None`
   not 0; a non-integer count is `None`. (Fails: keys absent.)
2. Schema: fresh DB has the six columns; an old-schema DB (9-column table created by hand, one row) is
   migrated in place, idempotent on a second open, old row intact with NULL counts; a read-only store on
   an unmigrated DB returns `[]` from `get_analyst_grade_history` and the old `get_analyst_snapshot`
   still returns its row.
3. `_apply_fmp_analyst` with a real `HistoricalStore` (conftest redirects the DB) and patched
   `fmp_client` legs: counts and label are stored, `as_of` is today, `fetched_at` is now; a second call the
   same day makes zero FMP calls (call-count assertion on both client functions); next-day (patched
   clock) one call per leg.
4. `take_snapshots`: a symbol with a daemon row for today makes zero `fmp_client` calls and returns
   `skipped_daemon_recent`; a daemon row from yesterday beyond the interval fetches; `force=True`
   fetches; a daemon-store read failure fetches.
5. `report`: three daemon rows on three days with a count change yields a grades revision with
   `observed_at` equal to the rows' `fetched_at`; `--as-of` before the last row excludes it (no
   lookahead); rows predating the columns give `insufficient_history` for grades but not for targets; a
   revision-store row on the same UTC date wins the dedupe.
6. Guard: no file under `signals/` and not `dto_models.py` contains `get_analyst_grade_history`,
   `grade_strong_buy` or `analyst_history` (source-text scan; the existing guard is convention only).
Existing tests to touch: none expected (`tests/test_production_steps_analyst_failure_sentinel.py`'s fake
store takes `**fields`; confirm it still passes). Run `tests/test_analyst_revisions.py`,
`tests/test_historical_store.py`, `tests/test_fmp_feeds_company.py`.

## B. Earnings: one download per symbol per cycle, and no full history

### How often today (code plus ledger)
Callers of `/earnings`:
| Caller | Where | Gate | Cache |
|---|---|---|---|
| Pipeline earnings feed (writer) | `pipeline/production_steps.py:3136` `fetch_earnings_rows(sym, strict=True)` inside `_apply_fmp_earnings` (`:3039`), called from `StrategyEvalStep.run` at `:4115` | DB `fetched_at` age vs `_earnings_refetch_hours` (`:2964`): 12 h within 2 days of an event, else 48 h x 0.75-1.0, plus the pre-weekend rule (16:00 ET Friday every row is due) | none in memory; the DB row is the cache |
| News catalyst (reader) | `signals/news_catalyst.py:659` `_cached_earnings_rows` via `fetch_next_earnings_any` (`:730`), from `NewsCatalystSignal.pre_compute` (`_fetch_symbol_inputs`, 4 worker threads), `llm/research.py:149`, details endpoint (`news_catalyst.py:~856`) | reads `earnings_events` first (`_stored_earnings_rows` `:690`); network only when the table has no recent fetch of the symbol | 6 h in-process, per ET date, successes only |
| Catalyst calendar CLI/MCP tool | `data/catalyst_calendar.py:167` `fmp_client.earnings(symbol)` | every run | none (separate process) |
| Research scripts | `scripts/lab_backtest.py:1082`, `scripts/backfill_news_history.py:213` | manual | pickle / none; they want full history |

**The double pull:** in one `StrategyEvalStep.run`, `run_pre_compute` (`:3984`) runs BEFORE
`_apply_fmp_earnings` (`:4115`). A symbol with no stored rows yet (every newly watched symbol, for example
the #1603 discovery auto-watch additions) is fetched by the news catalyst's network fallback, then fetched
again by the feed because the DB still has nothing. Same process (pid 31988), same cycle, seconds apart:
20 symbols x 2 = 40 calls today. For a symbol with stored rows the catalyst reads the DB, so there is no
duplicate. Steady state per symbol: about 1 call per 36 to 48 h (12 h near an event), one extra on the Friday
16:00 ET weekend rule. My estimate for 232 symbols is about 160 calls and 3.3 MB a day averaged over a week.

### B1. One shared cached read (the dedupe)
* `data/fmp_feeds_company.py`: a per-symbol memo inside `fetch_earnings_rows`, keyed `(SYMBOL, limit)`,
  TTL `_EARNINGS_FETCH_MEMO_SECONDS = 600` (longer than the gap between `pre_compute` and the feed inside
  one cycle, far below the 12 h cadence), per-symbol lock so the catalyst's 4 worker threads and the feed
  dedupe too, successes only (a failure or `strict` `None` is never memoised, an honest `[]` is),
  returns a copy of the rows. `reset_earnings_fetch_memo()` test hook. The feed's `upsert_earnings_events`
  then writes rows fetched up to 10 minutes earlier with a fresh `fetched_at`, which is correct (the
  cadence gate is about when we last asked FMP, not when the cache was warmed).
* Memo is on for all callers of `fetch_earnings_rows`; the lab/backfill scripts run in their own
  processes with `limit=None`, so they are unaffected.
* Risk: tests that call the real `fetch_earnings_rows` for the same symbol across tests with different
  mocked payloads would see a stale memo. Mitigation without touching `conftest.py`: reset in the fixtures
  of `tests/test_fmp_feeds_company.py`, `tests/test_news_catalyst*.py`, `tests/test_production_steps_fmp_*.py`.
  If an autouse reset in `conftest.py` proves necessary, the full `make local-ci` becomes required (tier rule).
* The news catalyst's own 6 h cache stays (it covers the no-stored-rows case on later cycles).

### B2. `limit` for earnings
* `fmp_client.earnings` already forwards `limit` (`data/fmp_client.py:1613-1625`, `params["limit"]`), and
  `fetch_earnings_rows` already accepts it (`fmp_feeds_company.py:165,200`). The documented parameter table
  (operator's local `~/.stockpy_local/fmp_docs/api-docs.md`, `/stable/earnings?symbol=&limit=&includeReportTimes=`,
  example `limit=100`) lists `limit`. What is **not verifiable offline**: the row order under `limit`
  (PR 3 left it off for exactly this reason, `docs/FMP_INTEGRATION.md` §15). The docs' single-row example
  shows a future date, which suggests newest first, but one row proves nothing.
* Minimum history per consumer (all read paths traced):
  | Consumer | Reads |
  |---|---|
  | Earnings blackout (`main_orchestrator.py:2661`, `HistoricalStore.next_earnings_by_symbol`) | `MIN(event_date >= today)` and `MAX(fetched_at)` |
  | `Days_To_Earnings`, `Earnings_Date` (`production_steps.py:3180`) | next row `event_date > as_of` (FMP lists at most 2 future rows per symbol today: measured max 2 over 266 symbols) |
  | `Last_EPS_Surprise_Pct` (`:3162`) | newest row with `eps_actual` not null |
  | News catalyst (`latest_fetch_earnings_dates`, `news_catalyst.py:690`) | dates >= today - 3 days from the latest fetch |
  | `_earnings_refetch_hours` (`:3026`) | one row near today |
  Nothing in the daemon reads a row older than the newest reported quarter. Lab L7 and
  `backfill_news_history` do read full history, through their own `limit=None` calls (unchanged).
* **Proposal: `FMP_EARNINGS_FETCH_LIMIT`, default 12** (0 = full history, the old behaviour). 12 rows =
  2 future + 10 past quarters (2.5 years). Measured on the 232 symbols stamped today: stored rows
  24,899, of which 2,656 (10.7%) fall inside the newest 12, so payloads shrink about 89% (about 20.9 KB to
  about 2.3 KB). Estimate: about 3.3 MB a day to about 0.4 MB a day, saving about 2.9 MB a day.
  The archive is not trimmed: `INSERT OR REPLACE` only touches returned rows, older stored rows stay.
* Order safety (because the order is unverified): new `data/fmp_recent_rows.py` (pure, no I/O):
  `rows_newest_first(rows)` (None under 2 rows; compares first vs last `date`), a process latch
  `limit_disabled()` / `disable_limit(reason)` / `reset_limit_latch()`. In `fetch_earnings_rows`, when
  `limit` was sent and the payload has `>= limit` rows: if it is **ascending**, log one WARNING telling the
  operator to set `FMP_EARNINGS_FETCH_LIMIT=0`, latch the limit off for the process, refetch once without
  `limit`, and use that. A payload shorter than `limit` is complete by definition. This turns a wrong order
  guess into one extra full call per process, never into a missing "next date" (which the blackout would read
  as "checked, none listed", i.e. allowed).
* Callers pass `limit`: `production_steps.py:3136`, `news_catalyst.py:681` (inside `_cached_earnings_rows`),
  `catalyst_calendar.py:167`. Scripts keep `None`.
* **Operator probe (one REST call, not run here):**
  `curl -s "https://financialmodelingprep.com/stable/earnings?symbol=PGR&limit=3&apikey=$FMP_API_KEY"`
  must return exactly 3 rows, first `date` the latest (a 2027 estimate), strictly descending. Report the
  result; the guard makes this a confirmation, not a prerequisite.

### Tests (`tests/test_fmp_pr6_earnings_dedupe_limit.py`; each fails on `origin/main`)
1. Feed + catalyst, same symbol, empty DB, same cycle: patched `fmp_client.earnings` called **once**
   (`_cached_earnings_rows` then `_apply_fmp_earnings`). Fails today (2 calls). Reverse order also 1.
2. Memo: two calls inside TTL make one request; a different symbol makes a second; past TTL (patched
   monotonic) refetches; a failure (`strict` `None`) is not memoised; an empty list is; 4 threads on one
   symbol make one request.
3. `limit` is sent by the feed, the catalyst fallback and `catalyst_calendar`, equals the setting, and is
   omitted when the setting is 0; `fetch_earnings_rows(sym)` default (scripts) sends none.
4. Order guard: a fake FMP that applies `limit` to an ASCENDING list triggers exactly one extra
   unlimited call, the latch, and correct rows; a descending fake with `limit` honoured makes one call;
   a short payload makes one call.
5. Consumer equivalence: for a stored 166-row history, results of `next_earnings_by_symbol`,
   `get_earnings_events(after=...)`, trailing surprise and `latest_fetch_earnings_dates` are identical
   whether the table was filled from the full payload or the newest-12 payload.
6. Setting default 12, range 0-500.
Existing tests to update: any fake `earnings(symbol)` lambdas in `tests/test_catalyst_calendar.py` that
reject the new `limit=` kwarg; `tests/test_production_steps_fmp_earnings_refresh.py`,
`tests/test_news_catalyst_stored_earnings.py` (call-count assertions).

## C. Dividends

### What the client and FMP accept
* `fmp_client.dividends(symbol)` (`data/fmp_client.py:1570`) takes **no** `limit` and sends only `symbol`.
  FMP's documented `/stable/dividends` parameters are `symbol` and `limit` (local docs
  `api-docs.md`, example `limit=100`; `docs/FMP_API_USAGE_GUIDE.md` §M15, §5.3). Whether the live Starter
  account honours it, and the order under `limit`, are **not verifiable offline**: probe once,
  `curl -s ".../stable/dividends?symbol=AAPL&limit=3&apikey=..."` must return 3 rows, newest first.
* Add `limit: Optional[int] = None` to `dividends()` mirroring `earnings()` (omitted when `None`).

### Consumers and minimum windows
| Consumer | Need | Verdict |
|---|---|---|
| Paper corporate actions (`execution/paper_corporate_actions.py`) | ex-dates after the symbol's earliest booked entry (`anchor`) up to today; applied exactly once by `store.corporate_action_applied`; fetched once per ET session per held symbol (27 symbols today, 27 calls, 22.4 KB each) | **trim**, only rows newer than `anchor` are used (`_accrue_dividends_for_symbol`, `:253`) |
| Fundamentals static cache (`data/market_data.py:1869` `_static_payload(... fmp_client.dividends)`, 7 d TTL, memory + disk) feeding `_dividends_series` into `FundamentalDataDTO._calculate_dividend_growth_rate` (`dto_models.py:219`) | DGR needs a frequency lookback (3 y), TTM windows and up to 5 y of comparison: about 6.5 years of rows, up to 78+ rows for a monthly payer, and the average payload is about 95 rows | **keep full history** (a `limit` here would turn DGR into NaN or a shorter span, and reaches scoring through Gordon fair value / payback) |
| `FMPProvider.get_dividends` (`market_data.py:1976`) | same full series | keep |
| Catalyst calendar `dividends_leg` (`catalyst_calendar.py:209`) | ex/pay dates in `[today, today+days]` = the newest few rows | trim with `limit=8` |

### Proposal
1. `dividends(symbol, limit=None)`.
2. `_default_fetch_dividends(symbol, limit=None)` and `FetchMemo.dividends(symbol, limit=None)` carry an
   attribute `supports_limit = True`; plain test fakes (`fetch_dividends=lambda s: ...`) stay one-argument
   and unchanged. `_process_symbol` (`:347`, fetch at `:370`) calls a new `_dividends_covering(fetcher, sym,
   anchor)`: if the fetcher supports a limit and `FMP_DIVIDENDS_RECENT_LIMIT_ENABLED`, request
   `n = max(6, ceil(days_since_anchor / 25) + 4)` rows (two announced-future rows, monthly payers, margin);
   n >= 40 means no limit. Accept the payload only when it **covers the window**: (a) fewer than `n` rows
   (full history returned), or (b) descending order and oldest ex-date <= the anchor's date (rows dated at
   or before the anchor are ignored by the loop, so nothing in the window is missing). Otherwise double `n`
   once, then fall back to no limit. An ascending payload under `limit` disables the limit for the process
   (same latch as earnings) and refetches in full.
3. `FetchMemo` keeps the **widest** payload per symbol with its coverage (`complete`, `oldest_ex`), so a
   second ledger (sleeves, lab) with an older anchor widens at most once and a younger anchor reuses it:
   still at most one request per symbol per cycle in the common case.
4. `catalyst_calendar.dividends_leg`: `limit=8`, same order guard.
5. Exactly-once per symbol/ex-date is unchanged: the apply/accrue keys, the per-session check markers and
   the anchor filter are not touched; only how many already-ignored old rows travel.

Expected: about 27 held symbols x (22.4 KB to about 1.8 KB) = about 0.55 MB a trading day saved (estimate,
depends on how many symbols are held). Small in bytes; the point is that corporate actions stop pulling
about 95 rows to read 1 to 3.
Not done, and why: sharing the corporate-actions payload with the fundamentals static cache. The static
cache lives 3.5 to 7 days, so reading it could miss an ex-date announced in the last week; corporate
actions need today's list. Option for a later PR (flag only): store dividend history in `HistoricalStore`
and merge a weekly `limit=8` top-up into it, which would also cut the static cache's full-history refetches
(about 121 symbols / 5.25 days x 22 KB, about 0.5 MB a day).

### Tests (`tests/test_fmp_pr6_dividends_window.py`; each fails on `origin/main`)
1. `fmp_client.dividends(sym, limit=8)` sends `limit=8`; `dividends(sym)` sends none; the fundamentals
   static cache path still calls it with no limit (spy).
2. Corporate actions with a fake newest-first FMP that honours `limit`: a position held 40 days requests
   `n` rows; ex-dates after the anchor are booked once across two cycles and after a restart (fresh memo);
   result equals the full-history run (book-for-book).
3. Window not covered (oldest returned ex-date > anchor, full page) widens once, then unlimited; short
   page accepted as complete; ascending payload triggers the latch and a full refetch with correct booking.
4. `FetchMemo`: two ledgers with different anchors cause at most the widening request, never a repeat of
   the same width.
5. Plain 1-arg fakes (existing `tests/test_paper_corporate_actions.py` style) still work.
6. `catalyst_calendar.dividends_leg` sends `limit=8` and still lists the same events.

## D. Endpoint inventory and removal candidates

Method: `fmp_client.py` wrappers, `grep` of every caller, the ledger path list, and reach checks for each
output. "Reach" = scoring (S), sizing (Z), execution (X), webapp (W), reports/exports (R). Base reference:
`docs/FMP_API_USAGE_GUIDE.md` §2; this table only adds verified reach.

| Endpoint (wrapper) | Daemon caller | Output read by | Reach |
|---|---|---|---|
| `quote` | `data/market_data.py:1389`, `execution/fmp_paper_broker.py` | prices, fills, sizing | S Z X W |
| `aftermarket-quote` | `execution/extended_quotes.py:304` | extended-hours quote book | X |
| `historical-price-eod/dividend-adjusted` | bar store top-ups, beta | scoring, backtests | S W |
| `historical-chart/1hour` | hold-window MFE/MAE, intraday | evaluation, excursion stats | R (and S via excursion study) |
| `profile` (`fmp_client.profile`, `company_profile`) | `get_fundamentals` static cache; `paper_liquidity.py:126`; `api/data_api.py:1046` | sector, market cap, name, ADV fallback | S X W |
| `key-metrics-ttm`, `ratios-ttm` | `market_data.py:1851` static cache | fundamentals DTO | S |
| `dividends` | static cache (DGR), paper corporate actions, catalyst calendar | DGR (S), ledger credits (X), agent tool | S X |
| `splits` | `paper_corporate_actions.py:183` | ledger split adjustment | X |
| `earnings` | feed, news catalyst fallback, catalyst calendar | blackout (X), catalyst proximity (S), `Days_To_Earnings` column | S X R |
| `news/stock` | `fmp_news_store`, sentiment | news catalyst, sentiment | S |
| `price-target-consensus`, `grades-consensus` | analyst feed (daemon), revisions CLI | `Analyst_*` dashboard columns, `analyst_history` archive | R only |
| `insider-trading/statistics` | insider feed (7 d) | `Insider_Buy_Sell_Ratio` column, `insider_stats` archive | R only |
| `sector-pe-snapshot`, `sector-performance-snapshot` | sector feed | `Sector_PE` etc. columns, `sector_snapshots` archive | R only |
| `economic-calendar` | `_apply_fmp_econ_calendar` (`production_steps.py:3458`), catalyst calendar | `Next_Macro_Event(_Date)` columns | R only |
| `treasury-rates`, `economic-indicators` | `data_engine.py:635` (flag) | `macro_history` | S |
| `exchange-market-hours` | `shared/market_hours.py:61-71` | `is_us_market_open_now`: agentic cycle/preflight, extended quotes (order submission gate) | X |
| `shares-float` | `market_data.py:1870` static cache | `sharesOutstanding` | see below |
| search/screener, `peers`, `historical-sp500-*`, `financial-scores`, `batch-index-quotes`, `standard-deviation`, `income-statement` | webapp on demand, CLIs, no production caller, or latched out of plan | not daemon downloads | n/a |

Findings on the four endpoints you named:
* **`shares-float`: nobody reads its output. Removal candidate.** Its only product is `sharesOutstanding`
  (`data/fmp_fundamentals.py:459-466`). The only reader on the FMP path is `processing_engine.py:742`, inside
  the branch that runs only when `inst_change is None`, and that branch needs `info['sharesShort']` and
  `info['sharesShortPriorMonth']`, which no provider maps (grep: only `processing_engine.py` mentions them;
  `data/fmp_fundamentals.py` and `data/yahoo_fundamentals.py` do not). So `short_prior` is always `None` and the
  proxy never computes. The other `sharesOutstanding` read (`market_data.py:731`) is the yfinance path with
  yfinance's own value. No webapp field. Residual: `api/data_api.py:314-330` passes the whole fundamentals dict
  through the `/fundamentals` response. Cost is small (about 121 calls a day, about 0.25 KB each, 30 KB) but
  it is dead weight under the principle. **Recommended action:** stop calling it in `get_fundamentals`
  (`market_data.py:1870`, pass `shares_float=None`; `map_fundamentals` already yields NaN). The crosscheck
  CLI (`data/fundamentals_crosscheck.py:575`) and `scripts/refresh_validations.py:4811` keep their own calls.
  Test fan-out: `tests/test_fmp_provider.py` (lines ~399-528 patch and assert it), `tests/test_fmp_fundamentals.py`,
  `tests/test_fmp_pr4_ttm_static_cache.py:39`. **Needs operator OK** (commit 5, droppable without affecting the rest).
* **`profile`: read, keep.** Feeds sector/market cap/name (scoring) and the paper liquidity ADV fallback
  (execution). One possible double pull: `fmp_client.profile` (static cache, 24 h) and `company_profile`
  (`paper_liquidity.py:126`, per ET day, own cache) fetch the same `/profile` for the same symbol. The ledger
  cannot confirm the overlap (callers are NULL on most rows); at 2.4 KB a call it is not worth a change. Flag only.
* **`economic-calendar`: read only by two dashboard columns (R); keep the feed, cut the cadence.** The daemon
  asks every cycle: 4 calls in 4 h at about 94.6 KB (US only, 60-day window) because
  `_ECON_CALENDAR_CACHE_TTL_SECONDS = 3600` (`data/fmp_feeds_market.py:443`) and the cycle is hourly. The
  consumer picks the next high-impact US event, which does not change intraday. **Change:** TTL 3600 to 43200
  (cache key already contains today's ET date, so it rolls daily). About 16 calls a day to 2: saves about
  1.3 MB a day, the largest single saving in this PR. Test: two `fetch_economics_calendar` calls 2 h apart
  make one request (fails today).
* **`exchange-market-hours`: read, execution-gating. Keep.** 41 calls in 4 h (about 200 bytes) come from
  several processes each with its own 60 s cache. The documented replacement (`holidays-by-exchange`, guide
  M11) is a separate change; flag only.
* Other unread-by-trading downloads (analyst, insider, sector, macro-event columns) are intentional forward
  archives (`analyst_history`, `insider_stats`, `sector_snapshots`) per the operator's decision: not removal
  candidates. The comment at `production_steps.py:4089` ("None of these eight is read by scoring, sizing, or
  execution") is stale for earnings: the earnings table now gates paper BUYs. Fix the comment.
* No-caller wrappers (`financial_scores`, `batch_index_quotes`, `standard_deviation`, `peers` wrong path)
  download nothing in the daemon; out of scope.

Largest remaining byte sinks in today's ledger, NOT touched here (for the next PR): `news/stock` 60.9 MB /
1,518 calls and `historical-price-eod/dividend-adjusted` 30.7 MB / 870 calls in the 4-hour window, both
inflated by the five restarts.

## E. Docs, settings, defaults, delivery

Files to change:
* `data/fmp_feeds_company.py` (A1, B1, B2), new `data/fmp_recent_rows.py` (B2/C), `data/fmp_client.py`
  (`dividends` limit), `data/historical_store.py` (A2), `pipeline/production_steps.py` (A3, earnings limit,
  comment at `:4089`), `data/analyst_revisions.py` (A), `signals/news_catalyst.py:681`,
  `data/catalyst_calendar.py:167,209`, `execution/paper_corporate_actions.py` (C), `data/fmp_feeds_market.py:443`
  (econ TTL), `settings.py` (two fields), `shared/env_io.py` (register both in the FMP block near `:450`),
  `pilots/settings_domains.py` (domain map, as `FMP_DIVIDENDS_STATIC_TTL_SECONDS` at `:84`), optional
  `data/market_data.py:1870` (shares-float).
* Settings (description text must state default, unit, and "0 = old behaviour"): `FMP_EARNINGS_FETCH_LIMIT:
  int = 12` (ge 0, le 500), `FMP_DIVIDENDS_RECENT_LIMIT_ENABLED: bool = True`. Do not regenerate the settings
  census/liveness files (nightly owns them).
* Docs: `docs/FMP_INTEGRATION.md` new **§19** (this PR; §17 is left to the PR 5 in flight): measured before
  with the ledger corrections above, the A/B/C/D changes, the order guard and the two operator probes, "analyst
  counts follow the forward-archive rule, no promotion into `signals/`", defaults changed, expected savings
  labelled estimates. Also update the §15 earnings paragraph ("No `limit` on `earnings`") and §15 dividends
  paragraph with a pointer to §19. `docs/architecture/data-layer.md`: the FMP-layer paragraph's
  `analyst_history` and `earnings_events` mentions, the `analyst_revisions` entry at line 27 (now reads the
  daemon's table, `skipped_daemon_recent`), and a "PR 6" block next to the PR 3/4 blocks (`:139`, `:154`).
  `docs/architecture/testing.md`: rows for the four new test files (table near `:294-298`).
  `docs/FMP_API_USAGE_GUIDE.md`: mark M12, M15 resolved for the daemon paths. Walkthrough and task files in `.claude/`.
* Defaults changed (for the PR body, "Defaults changed"): `FMP_EARNINGS_FETCH_LIMIT` new, 12 (was: full
  history); `FMP_DIVIDENDS_RECENT_LIMIT_ENABLED` new, True (corporate actions and catalyst calendar send
  `limit`; the static cache does not); earnings fetch memo 600 s (new constant); economic-calendar cache
  3600 s to 43200 s; `analyst_revisions snapshot` skips symbols the daemon stored today (new);
  `shares-float` no longer fetched by `get_fundamentals` (only if approved).
* Expected effect (estimates unless noted): earnings 3.3 to 0.4 MB/day and no duplicate first-cycle pulls
  (measured: 40 calls to 20 for the 20 new symbols today); dividends corporate actions about 0.55 MB/day;
  economic calendar about 1.3 MB/day; shares-float about 30 KB/day and 121 calls/day; analyst: no new
  downloads (2 calls per symbol per day unchanged, about 55 KB/day), CLI stops adding 2 per symbol.
  Total about 4.8 MB/day, about 0.4% of the 40 GB window. Honest framing: this PR is principle and call-count,
  not a big byte win.
* Delivery tier: runtime. Targeted tests:
  `tests/test_fmp_pr6_*.py`, `tests/test_analyst_revisions.py`, `tests/test_historical_store.py`,
  `tests/test_fmp_feeds_company.py`, `tests/test_fmp_feeds_market.py`, `tests/test_catalyst_calendar.py`,
  `tests/test_news_catalyst*.py`, `tests/test_production_steps_fmp_*.py`,
  `tests/test_production_steps_analyst_failure_sentinel.py`, `tests/test_paper_corporate_actions.py`,
  `tests/test_fundamentals_bottlenecks_2026_11_24.py`, `tests/test_fmp_client*.py`, plus (if shares-float) `tests/test_fmp_provider.py`,
  `tests/test_fmp_fundamentals.py`, `tests/test_fmp_pr4_ttm_static_cache.py`; then
  `make local-ci ARGS="--profile quick"`. Full `make local-ci` only if `conftest.py` or `tests/_*.py` must be
  touched (planned: not touched).

## Sequencing (commits)
1. A: store columns + migration + reader + feed + production_steps pass-through + tests.
2. A: `analyst_revisions` skip and merged report + tests.
3. B: `fmp_recent_rows`, memo, earnings limit, three call sites + tests.
4. C: dividends limit, corporate-actions window, memo widening, catalyst calendar + tests.
5. D: economic-calendar TTL + test; optional shares-float removal (operator OK).
6. Docs §19, data-layer, testing, FMP usage guide, `.claude` artifacts.

## Open items for the operator
* Run the two 1-call probes (earnings, dividends `limit` order). The guards make the PR safe either way.
* OK to drop `shares-float` from `get_fundamentals`?
* Confirm 12 earnings rows (2 future + 10 past) and the 12 h economic-calendar cache are acceptable.
* Not determinable offline: FMP row order under `limit` for `/earnings` and `/dividends`; whether the Starter
  plan honours `limit` on both; the exact steady-state calls per day (needs two warm days of ledger after
  deploy; compare `SELECT caller, symbol, count(*) FROM requests WHERE path='earnings' GROUP BY 1,2`).
