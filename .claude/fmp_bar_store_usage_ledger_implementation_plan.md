# Revised PR 2: one FMP bar store for bulk work, a byte ledger with job admission, and FMP client fixes

> **Revision 3b, 2026-12-01 (binding; supersedes D1 and every "set `FMP_PLAN_30D_LIMIT_MB=40000`" step below).**
> The boost lasts one month (bought 2026-12-01). `FMP_PLAN_30D_LIMIT_MB` stays the base plan (20000) and is never
> edited for a boost. The operator sets `FMP_PLAN_BOOST_MB=20000` and `FMP_PLAN_BOOST_UNTIL=2027-01-01T00:00-05:00`.
> `limit_mb()` drops back to the base on its own. While the boost is active, admission also requires that the window
> projected to the boost's end fit 0.9 × the base, so December's downloads still fit once it ends.
> The batch review (2026-12-01) found that projection counted every weekly re-anchor in full. The anchor now counts there
> only when the ledger does not cover the projected window's start. The non-job rate needs 6 active daemon hours
> (04:00-20:00 ET weekdays), not a full day. See RUNBOOK §3.34 and `.claude/fmp_pr2a_usage_ledger_walkthrough.md`.

**Revision 3, 2026-12-01.** This revision folds in Fable's review of revision 2
(`fmp_pr2_plan_fable_review.md`) and replaces revision 2 in full. Earlier inputs:
`fmp_bar_store_fable_advice.md`, `fmp_api_usage_reference.md` (the "guide") and `fmp_usage_plan.md`.

- **Out of scope:** PR 1 (merged as `1b09446a`) and PR 3 (daemon cuts, listed in §7).
- **Citations** refer to `1b09446a` in `/home/user/Stockpy`.
- **Labels:** [M] = measured, [E] = estimated. Bar rows are budgeted at 140 B each [M: guide §3.2].
- **Operator's stated values:** simple and robust. Take Fable's cuts unless the code shows a cut
  loses protection.

## Review items and where they land

| Item | Fix | Where |
|---|---|---|
| **B1** The 1b repair deletes rows by an unreliable `source` label (`historical_store.py:5586-5591`) | **The repair script is dropped.** The existing drift re-backfill already replaces a mixed symbol with one FMP fetch in a single transaction, and leaves rows untouched when the fetch fails (`5306-5342`). PR 1b keeps that check comparing against stored rows **whatever their label**, so pre-11-18 labels never matter. This is stronger than Fable's rework: there is no delete, no backup and no new script, and it runs only for symbols the daemon actually reads. | §1 |
| **B2** The 800-day per-request cap refuses daemon fetches; roles are undefined between 2a and 2b; `uvicorn` never runs `__main__` | **No per-request cap and no roles.** A request is *bulk* only inside an admitted job. Everything else is metered and never refused for budget; the only exception is one runaway cap on EOD bytes per process label per day. Local refusals get their own non-outage causes, so nothing falls back to yfinance because of a local rule. PR 2a wraps the three existing bulk callers in `admit()`. | §4.2, §4.3, §6 |
| **B3** The complete-manifest rule held the lab for a week on each delisted or halted name | A symbol is complete when it has a **definite vendor answer covering `end`**. Each symbol keeps two dates, `last_bar` and `checked_through`. No bar on `end` is still delivered. `inactive`, `delisted_before_end` and the two-confirmation rule are removed. | §3.2, §3.4 |
| **B4** A shared 400/404 latch could switch off `quote` or EOD bars everywhere | The **shared latch file is dropped**. A 400 becomes an error, never data, and is never latched. 404 handling is unchanged. Plan refusals are handled by a static table of *measured* refusals. | §5 |
| **B5** A failed second page could be recorded as "history starts here" | The store uses a **strict paginator**: any failed page writes nothing for that symbol. `history_exhausted` is set only by an explicit empty answer to `[start, earliest−1]`. An import never sets it. | §3.2 |
| I1 Overlap classifier undefined for the common case | **Two rules.** (1) A mismatch on the newest stored bar alone is a late revision: upsert it. (2) Any other Close mismatch: full refetch, within the allowance. Every mismatch is logged with its pattern. Report-only mode is **not** adopted; see §3.2. | §3.2 |
| I2 Admission can deadlock | Each job holds an `fcntl` lock, so a dead job's unused reservation is released. Jobs are admitted for the largest prefix that fits and resume later. The estimate includes the refetch allowance. | §4.3 |
| I3 The pipeline-tier refusal sits on the daemon path | **Dropped.** The pipeline label stays for reporting and alerts only. | §4.2 |
| I4 PR 1b re-fetches the whole window from Yahoo every outage cycle; FMP "no data" symbols are never stored | The unstored fallback frame is cached per symbol for 55 minutes. `CompositeProvider` stamps why it skipped the primary, and a definite "no data" or "value refused" allows storing the fallback. | §1 |
| I5 Seeding: pickle epochs, `earliest`, Close-only rows, volume zeros | Overlapping pickles are compared exactly, and the newer one wins. `earliest` is recorded as unknown. `need_ohlc` also fills Volume. A pickle 0 volume is imported as NULL. | §3.5 |
| I6 Finality needs two dates | `last_bar` + `checked_through`. A top-up starts at `last_bar − 5 sessions`. | §3.2 |
| I7 The guard does not match the callers; yfinance on refusal | The guard covers `fmp_client.historical_eod*` and the path literal only. A *refused* study reports "unavailable" and does not fall back to yfinance. | §6, §3.3 |
| I8 Bulk shares the daemon's request slot | Bulk jobs are admitted only outside 04:00–20:00 ET on weekdays, unless run with `--force` (D5). | §4.3 |
| I9 Ledger and store mechanics | One ledger insert per request (no per-request reservation); 100 ms busy timeout; drop and log on failure; `flock` plus a thread lock; TRUNCATE checkpoint; prune after 35 days. | §4.1, §3.1 |
| I10 Test isolation | Adds the store, ledger, lock-directory and job-lock fixtures, plus meter-off in the features-off baseline. | §8 |
| I11 Gap when the anchor expires; the sum is not stated | The sum is stated. Re-anchoring weekly is required (D2). A re-anchor before 12-31 closes the gap. | §4.4 |
| Minor | Delete `standard_deviation` and `fetch_realized_volatility`; parametrise `_fmp_bars_payload_to_df` rather than add a second parser; make the meter, limit and budgets `DANGEROUS_KEYS`; add a rollback note; the static table lists measured refusals only. The 45-day top-up rule is gone together with tiers. | §3.1, §4.5, §5 |
| Cuts | **Taken:** PR 2c deferred; shared latch file; pipeline refusal; per-request reservations; three-way classifier; `inactive`/`delisted` statuses; settings cut from about 17 to 5. **Kept:** the per-day beta cache and the ET clock fix, moved into PR 2a. The guide measures beta at about 550 rows per fundamentals miss (M3), the largest remaining daemon bar cost. | §7 |
| Missing decisions | Lab hold window, bulk hours, FMP connector for bars, universe size and deferring PR 2c are all added. The 1b repair decision is removed. D4's history-depth probe is run by the coordinator. | §13 |

## 0. Store decision (unchanged): `data/eod_bar_store.py`, separate from `price_bars`
`price_bars` holds the live daemon state and is the wrong home for the lab's history. Its `(symbol,
date)` key (`historical_store.py:133-147`) fits only one variant, while the lab needs two
(`lab_backtest.py:234-235`). It mixes vendor labels (§1), holds in-progress bars (`4712-4744`),
serves only "N days back from now" (`1320-1340`), and lives in the trading DB. Loading research
symbols into it would also change the lab's candidate list (`lab_backtest.py:251-254`). The store
reuses the existing finality rule (`881`, `5714`), the NYSE session helpers (`5649`, `5679`), the ET
clock (`5521`) and the `paper_lab.db` resolver pattern (`db_config.py:89-123`).

## 1. PR 1b (ships first): `price_bars` stores only primary-source frames

**Today.** When FMP raises, `CompositeProvider` returns the yfinance frame. It is stamped
`source="yfinance"` but not marked substituted (`market_data.py:2877-2879`). `_write_bars` refuses
only frames marked substituted (`historical_store.py:5390-5394`), so the yfinance frame is upserted
next to FMP rows. When FMP comes back, the drift check sees a gap: on 11-30, VABK re-backfilled twice
(8.0%, then 7.4%) and GWW once (0.21%). That is a source flip-flop, not dividends.

**Change** (`data/historical_store.py`, `data/market_data.py`):

1. **Store only primary-source frames.** A frame whose `attrs["source"]` is not the bars primary
   (`fmp` while FMP bars are on) is **served and never stored**. It goes through the same path as
   substituted frames (`_serve_substituted_bars`, `4981-5030`): no upsert, no drift repair, no
   scale-check record. The check happens before the final `_upsert_bars`, so a refused write never
   reaches `get_bars`' "DB path failed" fallback (`1424-1431`).
   - **Exception:** `CompositeProvider` stamps `attrs["primary_skip"]` with the reason it moved past
     FMP: `outage`, `no_data` (FMP answered an empty list) or `value_refused` (a `dead_param_value`
     latch, such as `^VIX`, `fmp_client.py:154-162`). A frame whose primary skip is `no_data` or
     `value_refused` may be stored; FMP has nothing for that symbol, so there is no scale to splice.
2. **Fallback cache (I4).** An unstored fallback frame is cached in process per `(symbol, lookback)`
   for 55 minutes. This cache is registered as RESETTABLE in `tests/_process_global_caches.py`.
   During an outage each symbol then costs at most one Yahoo window per hourly cycle. Without the
   cache, `_serve_substituted_bars` would re-request the whole window every call (`5011-5015`).
3. **Drift check: no change.** It keeps comparing a top-up against stored rows **whatever their
   label**. That is what repairs existing mixed rows. The first FMP top-up of a symbol with a
   yfinance tail that differs by more than 5e-4 runs the existing re-backfill, which replaces the
   whole span with one FMP fetch in one transaction. If that fetch fails, or comes back from
   yfinance (refused by rule 1), the stored rows are kept (`5306-5342`).
   - Residual: tails within 5e-4 remain. The vendors agree within 1e-4 (`scripts/verify_fmp_bars.py`).
   - This is why B1's "same-source drift check" is not adopted. Restricting the check to rows with
     the same label would stop that repair from running at all.
4. **No repair script.** B1 showed the label is unreliable for rows written before 11-18. Any
   label-based delete or selection risks losing good history. The drift path needs no label, uses
   only fetches the daemon already makes for symbols it reads, and never deletes before a successful
   fetch.
   - Cost: one whole-span FMP fetch per affected daemon symbol, at most 0.66 MB each. The VABK/GWW
     class is tens of symbols [E], so a few MB to tens of MB, once.

**Tests** (`tests/test_historical_store.py`, `tests/test_market_data.py`):
- A plain yfinance frame is served, not stored, and does not trigger the "DB path failed" fallback.
- A frame whose primary skip is `no_data` or `value_refused` is stored.
- The cache keeps an outage to one fetch per symbol per 55 minutes.
- A stored yfinance tail beyond 5e-4 is replaced by one FMP re-backfill.
- A failed re-backfill, or one served by yfinance, leaves the rows unchanged and served stale.

## 2. Routes to `historical-price-eod`, and what each one gets

All of them go through `_fmp_get` (`fmp_client.py:839`; the only `requests.get` is at `:903`), so the
ledger (§4) meters every route.

| Route | After this plan | Window and history | Variant | Point in time |
|---|---|---|---|---|
| `scripts/lab_backtest.py:387` → full range (end-keyed cache `432-461`; partial pickle written at `459-461`) | 2a: `admit()` before any fetch. 2b: `ensure` inside the job, then an **offline** `read_wide`. `--bars-cache` becomes an atomic snapshot of store data. | `[DEFAULT_STARTS[study], end]` (2004/2005/2009; `lab_scheduler.py:77-78`) | `dividend-adjusted` for returns; `non-split-adjusted` for the universe, trade prices and volume | `end` is the pinned last completed session (`lab_scheduler.py:100-115`). Reads return only final bars ≤ `end`. Dollar rules use the as-traded variant. |
| `scripts/lab_sleeve_build.py:396-419`, `620-655` | Same; plus the manifest gate (§3.4) | family start → pinned end; replay is a subset | same | Targets carry `manifest_sha` and `epoch_sha` |
| `scripts/refresh_validations.py:2205-2282` | 2a: `admit()`. 2b: `ensure(need_ohlc=True)` + read | `--start` 2005 → `--end` today | `FMP_BARS_ADJUSTMENT` | **Change:** an unfinished `end` bar is dropped; `bars_served_through` is recorded |
| `validation/harness.py:136-185` (SPY) | 2b: store read; on a refusal, **unavailable**, no yfinance tier (I7, `197-214`) | validation window | same | final bars only |
| `ml/forecast_backfill.py:268` (plain `historical_eod`: silently capped near 5,000 rows) | 2a: `admit()`. 2b: store; a refusal is not a watchlist strike (`309-320`) and does not fall back to yfinance (`290-303`) | UI window | `dividend-adjusted` | cap fixed |
| `FMPProvider` daily methods (`market_data.py:1335`, `1435`, `1692`): daemon top-ups and re-backfills, beta, `get_daily_bars_between`, the readonly-store path, about 40 provider callers | **Unchanged path** (PR 2c deferred). Metered; subject only to the EOD runaway cap (§4.2). 2a adds the per-ET-day beta cache and the ET clock fix (`1376`, `1443`). | as today | as today | as today |
| `scripts/verify_fmp_bars.py:160` | Allowlisted: the gate needs a fresh vendor answer | trailing | all | n/a |

## 3. `data/eod_bar_store.py` (PR 2b)

### 3.1 Storage
- **Database location.** `db_config.resolve_eod_bar_store_url()` returns the sibling file
  `LOCAL_DATA_ROOT/fmp_eod_bars.db`. It is never the main DB. WAL mode, `busy_timeout` 5 s,
  `journal_size_limit` 64 MB, TRUNCATE checkpoint when a job closes. Each per-symbol read is its
  own short transaction. The singleton is RESETTABLE.
- **`eod_bars`** `(variant, symbol, date, open, high, low, close, volume, fetched_at)`, WITHOUT ROWID.
  - It holds FMP answers only.
  - Parsing reuses `_fmp_bars_payload_to_df`, given a `missing_volume=None` parameter, so a missing
    volume is NULL instead of 0 (today it is 0, `market_data.py:946`). This keeps one parser.
  - Seeded rows carry Close only; OHLC is never filled from Close.
- **`eod_coverage` per (variant, symbol).**

  | Field | Meaning |
  |---|---|
  | `covered_from` | first stored date |
  | `last_bar` | newest final bar FMP returned |
  | `checked_through` | latest `end` that a complete, successful FMP answer covered |
  | `earliest_returned` | earliest date FMP returned; NULL when unknown |
  | `history_exhausted` | set only by the B5 probe |
  | `ohlc_from` | first date with complete OHLC |
  | `adjustment_epoch` | time of the last full fetch |
  | `last_audit_utc` | last weekly audit |
  | `status` | `ok` \| `rescale_pending` \| `vendor_truncated` |
  | `source` | `fmp` or `pickle:<file>` |

- **Locking.** A per-(variant, symbol) `fcntl.flock` file under `LOCAL_DATA_ROOT/fmp_eod_bars.locks/`,
  plus a process-wide `threading.Lock` per key (`fcntl` does not exclude threads), wraps any fetch.
  The wait is bounded at 5 s. A waiter serves the stored rows and leaves `checked_through` unchanged.
- **Synthetic-data gate.** Not applicable: the store has real vendor answers only, no cycle context,
  and idempotent writes.

### 3.2 `ensure(job, symbols, variants, start, end, need_ohlc=False) -> Manifest`

`ensure` runs only inside an admitted job (§4.3). `end` is clamped to the last final session. Each
(variant, symbol) goes through these steps:

1. **Strict pages (B5).** Multi-page windows use a new `fmp_client.historical_eod_full_range(...,
   strict=True)`. Strict mode **raises** if a follow-up page fails or comes back empty while the
   window is still open. The non-strict default (`1236-1247`) stays for other callers. A raised
   window writes nothing for that symbol, which is reported `not_fetched`.
2. **Cold fetch:** `[start, end]`.
3. **Backward extension (`start < covered_from`).**
   - Fetch `[start, covered_from + 5 sessions]`.
   - The overlap must match exactly (step 5). If it does not, do a full refetch: older data comes on
     today's scale.
4. **History floor (B5).** `history_exhausted` is set only when an explicit request for
   `[start, earliest−1]` returns an empty list. The first admitted job sends that probe once per
   symbol-variant where `earliest_returned` is unknown (~2,700 tiny calls [E]). An import never sets
   it.
   - **Truncation check.** A complete full refetch whose earliest date is later than the stored
     `covered_from` means `vendor_truncated`. Nothing is written and an alert is raised. Strict pages
     rule out a failed page as the cause. This feeds D4.
5. **Top-up (I1, I6).**
   - Fetch `[last_bar − 5 sessions, end]` and compare stored final bars on shared dates exactly
     (`|Δ| ≤ 1e-12·|x|`, Close and OHLC where stored). Only FMP rows are stored, so identical
     answers compare equal.
   - **Rule 1:** a mismatch on the newest stored bar only is a late revision. Upsert it.
   - **Rule 2:** any other Close mismatch is a full refetch of that symbol-variant in one
     transaction, recording a new `adjustment_epoch`. If the job's refetch allowance (300 MB) is
     used up, append nothing and set `rescale_pending`; it goes first next pass.
   - **Otherwise** insert any new bars, including any that appear inside the overlap.
   - **`checked_through`** advances to `end` after any successful complete answer, whether or not a
     bar for `end` exists. A halted or delisted name is therefore complete (B3).
6. **`need_ohlc` and `start < ohlc_from`.** Fetch `[start, ohlc_from + 5 sessions]`. It fills OHLC
   **and Volume** (I5). Close must match exactly; otherwise do a full refetch.
7. **Weekly audit.** Once a week per symbol-variant, fetch one random 20-bar window of old history
   (~2.8 KB) and compare it exactly. A mismatch triggers a full refetch. This costs about 33 MB a
   month [E]. Dividend refetches add about 180 MB a month for the dividend-adjusted variant
   [Fable, E].
8. **Stop on the first outage or refusal.** The remaining symbols are reported `not_fetched` with
   the cause.

**Every mismatch is logged with its pattern** (newest bar only; scattered; every bar), and the daily
mismatch rate is reported.

**Why not a report-only first week.** Fable proposes one (I1). It would leave every mismatched
symbol neither appended nor refetched, so the lab would hold for a week. That is the failure B3
removes. The 300 MB allowance already bounds what a wrong rule can cost. The operator reviews the
first week's rates (RUNBOOK). Above 20% the store alerts, because that means FMP revises more than
the newest bar.

### 3.3 Reads
`read(symbol, variant, start, end, allow_fetch=False)` and `read_wide(...)` serve final bars dated
within `[start, end]`. They raise only when `checked_through < end`, or when SPY has no bar on `end`.

Study code imports only this offline API. A refusal or `not_fetched` status is returned as
"unavailable". It never falls back to yfinance (I7).

### 3.4 Manifest (B3)
`ensure` returns these fields:
- `universe_sha` and `{symbol: last_bar}` for every requested symbol;
- the variants, `start` and `end`;
- `complete` = every symbol-variant has `checked_through ≥ end` and `status == ok`;
- `epoch_sha` = a hash of each symbol's `adjustment_epoch`.

There are no exclusion reasons. A symbol with no bar on `end` is delivered with its `last_bar`,
exactly as today, where only SPY must end on `end` (`lab_sleeve_build.py:406-413`).

**Incomplete** means some symbol was refused, hit an outage, is `rescale_pending` or
`vendor_truncated`, or was `not_fetched`. An incomplete manifest returns None through the existing
"no targets built; retried next pass" path. `load_family`, `replay_and_marks`, `load_bars` and
`refresh_validations` require `complete`. Target and universe records gain `manifest_sha` and
`epoch_sha`, so a later `_drift` push (`604-618`) can be traced to a re-adjustment. Snapshot pickles
are written via a temp file and `os.replace`; today's write is not atomic (`lab_backtest.py:461`).

### 3.5 Seeding with no network (I5)
`python -m data.eod_bar_store import-pickle <path> [--dry-run]`.

**What to import.** Use `lab_caches/scheduler/from2005_bars_2026-11-27.pkl`, plus `from2009` and
`from2004` when present. Never import `rehearsal_cache`, `quarantine` or `lab_2005_bars.pkl`: its last
bar is mid-session (`docs/experiments/l5_short_term_reversal.md:160-161`).

**Checks.**
- The key's variants must match (`lab_backtest.py:432-433`).
- Per-symbol counts are inspected first. A symbol missing from a pickle stays uncovered.
- SPY must be present in both variants.
- If the file's mtime is earlier than 16:30 ET on `end`, the `end` row is dropped.
- Where two pickles overlap, the overlapping dates are compared exactly. On any mismatch, that
  symbol is imported from the newer file only (I5).

**Row mapping.**
- `adj_close` becomes the dividend-adjusted Close.
- `raw_close` and `raw_volume` become the non-split-adjusted Close and Volume.
- OHLC and the adjusted Volume are NULL, and `earliest_returned` is NULL (unknown).
- `checked_through` is set to `last_bar` (11-27).
- A volume of 0 is imported as NULL. A legacy 0 cannot be told from a real one, and the lab maps NaN
  to 0 anyway (`validation/lab_books.py:297`), so lab results do not change.
- The import is idempotent and never overwrites FMP rows.

Close-only rows are enough for the lab, which reads only Close and Volume (`lab_backtest.py:451-453`).
`refresh_validations` passes `need_ohlc`.

Other commands: `status`, `audit`, and `seed` (an admitted job that prints its estimate first).

## 4. Ledger and job admission (PR 2a, in `_fmp_get`)

### 4.1 Ledger (I9)
`data/fmp_usage.py` (stdlib only) writes to `LOCAL_DATA_ROOT/fmp_usage/ledger.db`, not to
`quant_platform.db`.

**One insert per request, after the response:** `(ts_utc, pid, label, job_id, path,
bytes = len(resp.content), content_length, status)`.
- Error bodies, retries and quota refusals are recorded too. A transport error is recorded with
  unknown bytes.
- `label` comes from `sys.argv`/`__main__`: the daemon, `uvicorn:<app>` or `script:<module>`. It
  needs no setter (B2) and is used only for reporting and the runaway cap.
- The busy timeout is 100 ms. On failure the row is logged and dropped, so a quote never blocks.
  Rows are pruned after 35 days.
- Outside a job, a crash loses at most one row. Inside a job, the job's reservation covers any
  overshoot (§4.3).

**Usage arithmetic.** Used = the anchor (§4.4) + the sum of ledger bytes after the anchor's `as_of`
over the trailing 31 days (UTC timestamps; FMP's window granularity is not stated) + the unreleased
part of live job reservations. Usage is reported as an **upper bound**: the ledger cannot see the FMP
MCP connector (guide mcp:74), cloud sessions, other machines or the nightly network tests.

**First week.** Log `len(resp.content)` against `Content-Length` to confirm which one FMP counts.

**Shared quota stop.** An `http_quota` refusal (`fmp_client.py:949-962`) is written to the ledger.
Every process then refuses new jobs and new job requests for `FMP_COOLDOWN_SECONDS`.

### 4.2 What is refused (B2, I3)
- **Inside a job.** Requests carry `job=`; the store passes it through `historical_eod*` to
  `_fmp_get`. The job's reservation is the limit (§4.3).
- **Outside a job.** Requests are **never refused for budget**. The one exception is a runaway cap
  on **EOD bytes** per label per ET day, the constant `EOD_RUNAWAY_CAP_MB = 500`.
  - Measured daemon bar use is 3–5 MB a day (audit row 8) plus beta (guide M3; cut by the 2a beta
    cache). The leak this cap targets is a whole universe pulled outside a job.
  - The cap is per day, not per request, so the 806-day beta window, whole-span re-backfills and
    the 1,200-bar forward-test top-up (`forward_test_sleeves.py:89`) all pass.
- **Refusal causes.** Local refusals raise `FMPRequestSkipped` with new causes `not_admitted` or
  `local_cap`. Neither is in `OUTAGE_SKIP_CAUSES` (`fmp_client.py:254`), so PR 1's paper-fill
  fallback never fires on a local rule.
  - The bar chain still tries yfinance on any FMP error, so a bar frame refused by `local_cap` is
    served from yfinance and, after PR 1b, never stored. Bounded and correct.
- **No tiers and no pipeline-quota refusal.** News, fundamentals and earnings are never refused. They
  are about 50 MB a day [M], 7.5% of 20 GB over 30 days (Fable I3). Alerts at 50/80/95% of the limit
  report them.

### 4.3 Admission (B2, I2, I8)
`fmp_usage.admit(name, per_symbol_estimates, refetch_allowance_mb=300, force=False)` runs in one
`BEGIN IMMEDIATE` transaction.

**Headroom.** Admit the **largest prefix** of the symbol list whose estimate plus the allowance fits
under all of:
- `0.9 · L − used − 30 × (trailing-7-day non-job average)`, where L is `FMP_PLAN_30D_LIMIT_MB`;
- today's job bytes + the prefix ≤ `FMP_BULK_DAILY_BUDGET_MB`;
- the 7-day job bytes + the prefix ≤ `FMP_BULK_WEEKLY_BUDGET_MB`.

**Other conditions:**
- no shared quota stop is active;
- an anchor is present, or the ledger covers 31 days;
- **hours (I8):** outside 04:00–20:00 ET on weekdays, any time on weekends, or with `force=True`
  (CLI `--force`, which is logged).

**Releasing reservations.** The job holds `fcntl.flock` on `fmp_usage/jobs/<job_id>.lock` for its
whole life. Any process that finds a reservation whose lock is free reduces it to its settled bytes.
A killed job therefore cannot block the day or the week. `Job.close()` releases the unused part.

**Partial and refused jobs.** A prefix-admitted job processes only its prefix. Its manifest is
incomplete, and the next pass resumes from the store. This is how a 1.8 GB cold reload takes two
nights under a 1,500 MB daily cap. Refusing the whole list happens before any request: exit code 75,
no write, one push.

**PR 2a admission wiring.** PR 2a wraps the three existing bulk callers in `admit()`:
`lab_backtest.load_bars`, `refresh_validations._fetch_fmp_ohlcv_batch` and `forecast_backfill`. Each
estimates `symbols × variants × rows × 140 B`. `fetch` then runs only for the admitted prefix, and a
prefix shorter than the full list writes **no** pickle and builds nothing. The lab's full reload
(~1.7 GB) exceeds the daily cap, so the lab stays held until PR 2b (D3).

### 4.4 Anchor (I11, D2)
`python -m data.fmp_usage anchor --mb 20720 --as-of 2026-12-01T10:15-05:00 --note "FMP dashboard"`
stores one row tagged `measured_by=fmp_dashboard`.

- **Lifetime.** The anchor counts **in full** for 30 days after `as_of`; it is never split by day
  (CONSTRAINT #4). A new anchor replaces the old one and prints Δdashboard/Δledger as a calibration
  check. An anchor older than 7 days raises an alert.
- **The gap at expiry.** The ledger starts when PR 2a deploys, so it covers 31 days only from about
  early January. **A re-anchor on or before 12-31 is required.** Its own 30 days run past that point.
  With no anchor and a ledger shorter than 31 days, jobs are refused: unknown is not zero.
- **Headroom.** With L = 40,000 (D1), jobs get about 0.9 × 40,000 − 20,720 − ~1,500 ≈ 13.8 GB, still
  bounded by the daily and weekly caps. With L = 20,000, jobs are refused and nothing else is.

### 4.5 Settings (minimum)
| Setting | Default | Keyset |
|---|---|---|
| `FMP_USAGE_METER_ENABLED` | `True` | `DANGEROUS_KEYS` |
| `FMP_PLAN_30D_LIMIT_MB` | `20000` (base plan); operator sets `40000` while the boost is paid (D1) | `DANGEROUS_KEYS` |
| `FMP_BULK_DAILY_BUDGET_MB` | `1500` | `DANGEROUS_KEYS` |
| `FMP_BULK_WEEKLY_BUDGET_MB` | `4000` | `DANGEROUS_KEYS` |
| `EOD_BAR_STORE_ENABLED` | `True`. `False` turns the store into a metered pass-through and **also stops the lab** (RUNBOOK) | `ALLOWED_KEYS` |

**Constants, with comments:** the 0.9 headroom factor; `EOD_RUNAWAY_CAP_MB = 500`; the 300 MB
refetch allowance; the 20-bar audit window; alerts at 50/80/95%; bulk hours 20:00–04:00 ET; the 100
ms ledger timeout; the 35-day prune.

**Dropped:** the boost pair, the DB URL override, the plan tier, the pipeline fraction, the latch TTL
and threshold, the cold-fetch maximum, `FMP_UNLABELLED_EOD_MAX_DAYS`, `LAB_BARS_MIN_COVERAGE` and the
canary.

Read surfaces: the `python -m data.fmp_usage` CLI, `data_health` and a Diagnostics card.

## 5. FMP client fixes (PR 2a)

1. **Static table of measured Starter refusals.** `_fmp_get` skips these with zero network
   (`FMPRequestSkipped("not_in_plan")`, not an outage). Each entry needs a refusal measured on this
   account (Fable minor):

   | Endpoint | Measured refusal |
   |---|---|
   | `batch-quote` | 109 calls, 98% bad [M dashboard] |
   | `income-statement-ttm` | HTTP 402 latches on 11-29 and 11-30 [M `fmp_plan_skips.json`] |
   | `historical-chart/1min` | 402 on 11-26 [M] |
   | `historical-sp500-constituent` / `historical-sp-500` | 1 bad call [M] |

   Endpoints refused on the pricing page only (`batch-quote-short`, `batch-index-quotes`, the bulk
   endpoints) have no production caller. They are listed in `docs/FMP_INTEGRATION.md`, not enforced.

   Consequences: `FMPProvider.get_quotes_batch` goes straight to `_quotes_one_by_one`
   (`market_data.py:1244-1269`), so `pilots/price_provider.py:168` and `api/data_api.py:861-866` get
   FMP `/quote` rather than the yfinance whole-batch fallback (`2614-2621`). `get_fundamentals` stops
   calling `income-statement-ttm` (`1631`) and uses the existing `ratios_ttm` fallback
   (`data/fmp_fundamentals.py:91-99`). `data/fmp_universe.py:64-67` uses its Wikipedia path.
2. **A 400 is an error, never data (B4).**
   - Today `_fmp_get` has no 400 branch. A 400 body is counted as a success and returned, unless it
     matches `_ACCESS_DENIED_MARKERS` (`1022-1058`).
   - New: it raises `FMPBadRequest(kind="http_400")`. This is not an outage, and it is **not
     latched**, because the latch key ignores symbol and date (`164-177`).
   - Unchanged: 404 handling (`1013-1020`) and the per-process 402/403 latch. There is no shared
     latch file. Quota bodies never latch (`943-962`, pinned by a test).
3. **Wrong paths (guide M14).**
   - `peers` becomes `stock-peers` (`1636`); re-probe before trusting `docs/FMP_INTEGRATION.md:24`.
   - `historical-sp-500` becomes `historical-sp500-constituent` (`1631`). It is in the table, so
     Starter never calls it.
   - `standard_deviation` (`1639-1641`) is deleted, with its only user
     `data/fmp_feeds_market.py::fetch_realized_volatility` (`:441`) and that function's tests
     (`tests/test_fmp_feeds_market.py:342-401`). Neither has a production caller.
4. **`economic-calendar`.** Send the documented `country=US` (`fmp_client.py:1605-1612`, callers
   `data/catalyst_calendar.py:262` and `pipeline/production_steps.py:3373`). This saves about 368 KB
   per call [M guide §3.1].
5. **Beta and the ET clock (the parts of PR 2c that are kept).**
   - Cache each symbol's beta per ET trading day, RESETTABLE. The guide (M3) puts the current cost at
     about 550 rows per fundamentals miss, every 2.5–5 h.
   - `FMPProvider` uses the ET clock seam instead of `date.today()` (`market_data.py:1376`, `1443`).

## 6. Guard (PR 2b)
- **The hard stop is the ledger and admission in `_fmp_get`.** A test pins `fmp_client.py:903` as the
  only `requests.get` to the FMP base URL.
- **AST test `tests/test_fmp_eod_single_store_guard.py`.** It walks the tree with
  `iter_repo_files`, like `tests/test_no_missing_call_timeouts.py:47-77`. It flags any attribute,
  import, bare-name or `getattr` use of `historical_eod`/`historical_eod_full_range`, and any
  `historical-price-eod` literal, outside the allowlist.
  - Allowlist: `data/fmp_client.py`; `data/eod_bar_store.py`; `scripts/verify_fmp_bars.py` (a gate);
    `data/market_data.py` (the daemon path, kept while PR 2c is deferred; its three sites are pinned
    by count).
  - `get_daily_bars_between` is **not** flagged (I7): it has callers on the composite provider, and
    the meter covers them.
  - The test also fails on a stale allowlist entry and self-tests each pattern.
- **Behaviour test with a counting fake transport.** Run the lab load and `refresh_validations`
  twice: the second run issues zero EOD requests. A next-day run issues at most one top-up per
  symbol-variant.
- **AST test: studies use the offline API.** `ensure` may be called only from the job runners
  (`lab_sleeve_build`, `lab_scheduler`, `lab_backtest.main`, `refresh_validations`,
  `forecast_backfill`, the store CLI).

## 7. File-by-file

**PR 1b.** `data/historical_store.py`: primary-source check before upsert; storing allowed on a
stamped `no_data` or `value_refused` skip; the fallback cache; `data/market_data.py`: the
`primary_skip` stamp; tests and the known-issues doc.

**PR 2a.** New `data/fmp_usage.py` (ledger, admit, anchor, CLI); `data/fmp_client.py`: the ledger
insert and job check in `_fmp_get`; the `job=` keyword on `historical_eod*`; `strict=` on
`historical_eod_full_range`; the static table and the 400 branch; the path, `country` and deletion
fixes; `reset_fmp_rate_limiter` clears the new state; `data/market_data.py`: the batch quote path,
fundamentals without `income-statement-ttm`, the beta day cache, the ET clock;
`data/catalyst_calendar.py` and `pipeline/production_steps.py` (`country=US`);
`data/fmp_feeds_market.py`: delete `fetch_realized_volatility`; `scripts/lab_backtest.py`,
`scripts/refresh_validations.py`, `ml/forecast_backfill.py`: `admit()` wrapping; no partial pickle
or build; no strike or yfinance fallback on a refusal; `settings.py` and `settings_keysets.py`;
`observability/data_health.py` and `shared/research_diagnostics.py`; `conftest.py` and
`tests/_process_global_caches.py` (§8).

**PR 2b.** New `data/eod_bar_store.py`; `db_config.resolve_eod_bar_store_url`;
`_fmp_bars_payload_to_df(missing_volume=...)`; `scripts/lab_backtest.py`,
`scripts/lab_sleeve_build.py`, `scripts/lab_scheduler.py`: store, manifest gate, record hashes,
atomic snapshot; `scripts/refresh_validations.py`, `validation/harness.py`,
`ml/forecast_backfill.py`: read through the store; `conftest.py`; the guard and behaviour tests.

**Deferred: PR 2c** (daemon bars through the store; D8). The daemon's bars are 3–5 MB a day, already
metered, capped and kept clean by PR 1b.

**PR 3 (daemon cuts, unchanged scope).** News: one shared article store and an incremental `from`;
earnings through `earnings-calendar`, refetching only changed symbols (~820 calls a day today);
`holidays-by-exchange` instead of `exchange-market-hours` polling. This touches order gating, so it
needs half-day tests; an in-progress bar built from the cycle's `/quote`, only after a 2-week parity
log against the EOD bar; fundamentals TTM TTL; a probe of the `income-statement` refusal.

## 8. Tests (offline)

**`tests/test_eod_bar_store.py`**
- **Top-up rules.** An unchanged answer compares equal. A newest-bar-only change is upserted. A
  common-ratio move or scattered re-rounding triggers a full refetch. A 3e-5 dividend is detected.
  Past the allowance, the symbol goes `rescale_pending` with no append.
- **Dates and pages.** `checked_through` advances on an answer with no `end` bar, so a halted name is
  complete. A failed second page writes nothing and never sets `history_exhausted`; only an empty
  probe sets it. Truncation is detected, the seam check runs, and `need_ohlc` fills Volume.
- **Finality and mechanics.**
  - No partial bars are stored (checked at 15:59, 16:29 and 16:31 ET, and on the 13:00 half day).
  - A read raises only when `checked_through < end` or SPY has no `end` bar.
  - `allow_fetch=False` makes zero calls.
  - Two processes and 16 threads produce one fetch.
  - The outage stop holds.
  - Missing volume is stored as NULL.
  - Nothing is written under the real `LOCAL_DATA_ROOT`.

**`tests/test_eod_bar_store_manifest.py`**: one `not_fetched` symbol among 1,000 → no targets; a
delisted name → complete; the hashes appear in records; a resumed job does not refetch; the snapshot
write is atomic.

**`tests/test_eod_bar_store_import.py`**: count checks; mtime finality; a mismatch on overlapping
pickles → the newer file wins; `earliest` is unknown; 0 volume → NULL; missing SPY aborts; the
import is idempotent.

**`tests/test_eod_bar_store_lookahead.py`**: perturb the vendor's bars after T: reads through T are
bit-identical; indicators through T are bit-identical: the lab universe rule and `losers`/`low_vol`,
an SMA and RSI (`processing_engine.py`), and Aroon (`refresh_validations.py:2300`); after a
re-adjustment, return indicators agree within 1e-12; the store path equals the legacy parse.

**`tests/test_fmp_usage.py`**
- **Ledger:** one insert per request, dropped on timeout.
- **Admission:** a two-process race in which one prefix wins; a killed job's reservation is released
  through its free lock; prefix resume; the hours rule and `--force`.
- **Anchor:** the sum, expiry and re-anchor; with no anchor and a short ledger, jobs are refused.
- **Caps and causes:** the runaway cap is per label per day; an 806-day beta and a whole-span
  re-backfill are not refused; the shared quota stop works; `local_cap` and `not_admitted` are not
  outages.

**`tests/test_fmp_client.py`**: the static table makes zero calls; a 400 raises and never latches; a
quota body never latches; `country=US`; `stock-peers`; `strict=True` raises on a failed page.

**Other test files**: `tests/test_market_data.py`: batch quotes one by one, the beta day cache, the
ET date, and the PR 1b stamp; `tests/test_historical_store.py`: the PR 1b tests; `tests/test_lab_*`,
`tests/test_refresh_validations.py`, the harness and forecast-backfill tests (no strike, no yfinance
on a refusal); `tests/test_fmp_feeds_market.py`: the deleted tests are removed; the §6 guard and
behaviour tests.

**Isolation (I10), root `conftest.py`**
- `_isolate_fmp_usage_in_tests` (ledger, anchor and job-lock directory) and
  `_isolate_eod_bar_store_in_tests` (DB and lock directory), each with a session-baseline redirect.
- `FMP_USAGE_METER_ENABLED=False` in `_FEATURES_OFF_BASELINE_FOR_TESTS` (`conftest.py:574`), so tests
  that fake `requests.get` never open a ledger.
- The beta day cache, the PR 1b fallback cache and the store singleton are RESETTABLE in
  `tests/_process_global_caches.py`.

## 9. Defaults changed (state these in each PR)

**PR 1b**: frames from a non-primary source are served but never stored, unless FMP has no data for
the symbol; unstored fallback frames are cached for 55 minutes.

**PR 2a**: the ledger is on; bulk callers need admission and run 20:00–04:00 ET; there is a 500
MB/day EOD runaway cap per label; the static table skips the measured out-of-plan endpoints; a 400
is an error; batch quotes go one by one through FMP `/quote`; `income-statement-ttm` is no longer
called; `economic-calendar` is US only; wrong paths are fixed, and
`standard_deviation`/`fetch_realized_volatility` are deleted; beta is cached per ET day. **The lab
cannot reload until PR 2b.**

**PR 2b**: the lab, `refresh_validations`, the harness's SPY and the forecast backfill read the
store; a complete manifest is required; no end-dated fetch-cache pickles; an unfinished `end` bar is
dropped.

## 10. Docs
- **`docs/FMP_INTEGRATION.md`:** §13 on the ledger, admission, the runaway cap and the anchor. §14
  on the EOD store: two dates, two overlap rules, the audit, strict pages, the manifest and seeding.
  Also the measured-refusal table and the pricing-only list, a fix for the `/peers` claim, and the
  5-year question.
- **`docs/architecture/data-layer.md`:** the new module; the `LOCAL_DATA_ROOT` layout
  (`fmp_eod_bars.db`, `.locks/`, `fmp_usage/`); the rule that `price_bars` stores primary-source
  frames only. **`docs/architecture/testing.md`:** the new tests.
- **`docs/RUNBOOK.md`:** usage is reported as an upper bound. Re-anchor weekly and before 12-31.
  Update `FMP_PLAN_30D_LIMIT_MB` when the boost starts or ends. Document what each refusal cause means
  and what exit 75 means, bulk hours and `--force`, and seeding followed by a scheduler reload (never
  from `lab_2005_bars.pkl`). Add the first-week mismatch review. Note that
  `EOD_BAR_STORE_ENABLED=false` stops the lab. Stage any "recheck everything" as an admitted
  multi-night job.
- **`docs/known_issues`:** update `fmp_data_usage_limit_2026_11.md`. Add
  `price_bars_unmarked_fallback_frames_2026_12.md` (PR 1b). Add
  `fmp_eod_truncation_and_bad_request_2026_12.md`, covering the forecast backfill's 5,000-row cap,
  partial `_full_range` pages, a 400 returned as data, volume set to 0 when missing, and non-atomic
  pickles.
- **`CLAUDE.md`/`AGENTS.md`**, one line: "FMP daily-bar history for studies goes only through
  `data/eod_bar_store.py` inside an admitted job (AST-guarded); `price_bars` stores only
  primary-source frames."
- **Experiment notes** (dated, append-only, each saying what is unchanged):
  - `lab_README.md`: the lab is held from 12-01 until 2b and seeding (D3); the store is the bar
    source; the manifest rule and record hashes; frozen reads are unchanged.
  - `l5`/`l6`/`l9`: `lab_2005_bars.pkl` is not imported.
  - `docs/VALIDATION_STRATEGY_FIX_LOG.md`: `bars_served_through`.
- **PR artifacts:** `.claude/fmp_bar_store_*`.

## 11. Order, verification and operator steps

**Merge order:** PR 1b, then PR 2a, then PR 2b. PR 2c is deferred. Each PR is in the runtime tier,
so each needs a plan, the quick gate, and a full `make local-ci` (each one changes `conftest.py`).

```bash
pytest tests/test_historical_store.py tests/test_market_data.py -q                                        # 1b
pytest tests/test_fmp_usage.py tests/test_fmp_client.py tests/test_market_data.py tests/test_fmp_feeds_market.py \
       tests/test_lab_backtest.py tests/test_refresh_validations.py tests/test_forecast_backfill*.py -q     # 2a
pytest tests/test_eod_bar_store*.py tests/test_fmp_eod_single_store_guard.py tests/test_lab_sleeve_build.py \
       tests/test_lab_scheduler.py tests/test_lab_backtest.py tests/test_refresh_validations.py -q         # 2b
pytest tests/test_process_global_cache_isolation.py tests/test_offline_network_guard_pinned.py \
       tests/test_no_missing_call_timeouts.py tests/test_measure_settings_census.py tests/test_agent_docs_sync.py -q
make local-ci ARGS="--profile quick" && make local-ci
```

**Operator steps:**
1. After PR 1b, watch the log for one-time FMP re-backfills of the mixed symbols (VABK, GWW) and
   confirm no "DB path failed" lines appear.
2. After PR 2a, set `FMP_PLAN_30D_LIMIT_MB=40000` (D1) **first**.
3. Then record the anchor (D2): `python -m data.fmp_usage anchor --mb 20720 --as-of
   2026-12-01T10:15-05:00`.
4. After PR 2b, run `python -m data.eod_bar_store import-pickle <scheduler pickle> --dry-run`, then
   the real import, then `status`. No network is used.
5. After 20:00 ET, run `python -m scripts.lab_sleeve_build --rehearse <last session> --dry-run`.
   Expected: admission, the history probes, top-ups and ex-dividend refetches. Check
   `python -m data.fmp_usage`.
6. Reload `com.investyo.lab-scheduler`.

## 12. Risks
- **FMP revises older bars, or rounds inconsistently.** Rule 2 then refetches often. The allowance
  bounds the cost, there is an alert above a 20% mismatch rate, and the first-week review decides
  whether rule 1 should cover more than the newest bar.
- **One stuck symbol holds the lab for a night.** This is intended (fail closed). Pending symbols go
  first the next night.
- **FMP enforces 5 years.** Full refetches then mark symbols `vendor_truncated`, and the lab holds
  (D4).
- **The ledger is an upper bound.** It cannot see connector, cloud or other-machine spend;
  re-anchoring corrects it. If the anchor lapses with no re-anchor, jobs are refused until the
  ledger covers 31 days.
- **PR 1b only repairs symbols the daemon tops up.** Mixed rows elsewhere stay, and nothing reads them
  (the lab reads the store).

## 13. Decisions for the operator
1. **D1, plan limit.** Set `FMP_PLAN_30D_LIMIT_MB=40000` while the boost is paid, and back to 20000 the
   day it ends. *Recommendation:* set it before the anchor, and keep the boost at least until
   2026-12-31, when the Nov 24–29 spike rolls off.
2. **D2, anchor.** Record 20,720 MB as of 2026-12-01, then re-anchor from the dashboard weekly,
   including once by 12-31 (I11). *Recommendation:* yes. With no anchor, jobs are refused until the
   ledger covers 31 days.
3. **D3, lab hold and the manifest rule.** The scheduler stays unloaded from PR 2a until PR 2b is
   merged and seeded. Targets require a complete manifest, as defined in B3.
   *Recommendation:* accept about a one-week hold, recorded as a dated lab amendment. If the hold
   must be shorter, merge 2a and 2b together.
4. **D4, history depth and the as-traded variant.** The coordinator probes SPY for January 2005.
   *Recommendation:* if FMP serves that history, keep the 2004/2005/2009 starts with truncation
   detection. If it does not, choose between shortening the studies, re-deriving locally (with a 1e-5
   agreement check) and upgrading. Also probe once after the next ex-date whether `non-split-adjusted`
   moves on dividends; if it does, the price floor reads a level that embeds dividends.
5. **D5, bulk hours.** Jobs run 20:00–04:00 ET on weekdays and any time on weekends; daytime runs need
   `--force`. *Recommendation:* yes, so manual `refresh_validations` runs move to the evening.
6. **D6, agents and the FMP connector.** Connector calls bypass the ledger but count toward the
   limit (guide mcp:74). *Recommendation:* allow quotes and small lookups, but never bar history.
   State this in CLAUDE.md and the agent skills, and re-anchor after heavy agent use.
7. **D7, lab universe size.** 1,359 candidates in two variants are what drive the cost.
   *Recommendation:* keep them. With the store, the steady state is about 20–35 MB a night plus about
   180 MB a month of dividend refetches [E]. Revisit if jobs exceed 1 GB a month.
8. **D8, PR 2c and PR 3.** *Recommendation:* defer PR 2c indefinitely; the beta day cache and the
   ET clock fix move into 2a. In PR 3, adopt `earnings-calendar` (a new endpoint for an existing
   feature; it cuts about 820 calls a day). Adopt the `/quote`-built bar only if a 2-week parity log
   matches the EOD bar.

---
## Revision 3a, 2026-12-01: operator decisions and Fable's targeted re-review (binding)
**Operator answers.**
- Approve all recommendations D1, D2, D4, D6, D7, D8.
- D3: ship 2a and 2b as fast as possible, today if the gates pass. Keep the lab scheduler unloaded until 2b is merged and seeded, then resume.
- D5: bulk jobs run in the evenings (20:00-04:00 ET weekdays) and on weekends; daytime runs need `--force`. Stay mindful of the data limit: every admitted job prints its reservation and the remaining budget before it starts.

**B1, Fable fix adopted (PR 1b).** The drift check only compares the freshly fetched tail (`historical_store.py:4746-4748`, `5277-5282`). Whole-span yfinance writes during the outage were recorded as scale-checked (`4899-4908`, `5328`), so the deep check never runs for them.
- PR 1b ships a one-shot, dry-run-first script. It deletes `price_bars_scale_check` rows (never bars) for every symbol with `price_bars.fetched_at >= 2026-11-30T19:00Z`, the outage start; take the exact start from the first FMP 429 in investyo.log.
- It prints the symbol count and the cost estimate (up to 0.66 MB each, against the 500 MB/day cap) before it acts.
- The next FMP top-up then deep-checks and replaces any mismatching span (`4841-4870`).
- Within-tolerance rows keep yfinance OHLC/Volume until the next re-adjustment. This is accepted and documented.
- Symbols not topped up (readonly stores, symbols that left the universe) are not repaired. This is documented as a known limit.

**B2 conditions adopted (PR 2a).**
- (1) `primary_skip` stores nothing for any cause except a literal `[]` answer or `dead_param_value`. A malformed payload is never `no_data`.
- (2) Hitting `local_cap` raises exactly one alert per label per ET day.
- (3) The cap check fails open, with one ERROR log line, if the ledger is unreadable.
