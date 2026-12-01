# FMP bar store PR 2b: walkthrough

Plan: `.claude/fmp_bar_store_implementation_plan.md`. Task list: `.claude/fmp_bar_store_pr2b_task.md`.

## What changed

Studies and bulk jobs (the paper lab, `refresh_validations`, the harness's SPY overlay, the forecast
backfill) now read FMP daily-bar history from one store, `data/eod_bar_store.py`
(`LOCAL_DATA_ROOT/fmp_eod_bars.db`), instead of fetching the whole window from FMP on every run.

* **Fetch only inside an admitted job.** `EodBarStore.run_job()` estimates the bytes per symbol, asks the
  PR 2a ledger (`data.fmp_usage.admit`) for the largest prefix that fits, runs `ensure()` for it and closes
  the job. A run with nothing to fetch needs no admission. The two PR 2a touch points are two small
  functions: `_admit_job` and `_fetch_eod_rows` (`historical_eod_full_range(..., strict=True, job=job)`).
* **Two dates.** `last_bar` and `checked_through` per (variant, symbol): a halted or delisted name is
  complete without a bar on `end` (B3).
* **Exact overlap rules.** Newest bar only = late revision, upserted; anything else = full refetch in one
  transaction within a 300 MB allowance, else `rescale_pending`. Seam checks for backward extensions,
  `need_ohlc` fills, a weekly 20-bar audit, truncation detection (`vendor_truncated`).
* **Offline reads and a manifest.** Studies build nothing from an incomplete manifest; sleeve targets,
  universe snapshots and reads record `manifest_sha` / `epoch_sha`.
* **Seeding with no network** from the scheduler's pickles (`import-pickle`).
* **Guard.** `tests/test_fmp_eod_single_store_guard.py` keeps every other module off FMP's EOD endpoint.

## Defaults changed

* New `EOD_BAR_STORE_ENABLED=true`: the lab, `refresh_validations`, the harness's SPY overlay and the
  forecast backfill read the store; `false` is a metered pass-through and stops the lab.
* `refresh_validations` clamps `--end` to the last final session and records `bars_served_through`; an
  incomplete manifest fails the price download (no partial validation).
* The harness's SPY overlay has no yfinance tier while the store is on (unavailable instead).
* The forecast backfill reads the store; a refusal is no watchlist strike and gets no yfinance fallback.
* The lab's bars caches are per-family snapshots (`<family>_bars_snapshot.pkl`), written atomically; no
  end-dated fetch-cache pickles.
* Daytime manual runs need `--force` (bulk hours come from PR 2a's admission).

## Verification

See the PR body for the pytest commands and counts. The tests fake FMP and the PR 2a ledger
(`tests/_eod_bar_store_fakes.py`); nothing touches the network or the real `LOCAL_DATA_ROOT`.

## Operator steps

`docs/RUNBOOK.md` §3.35: import the scheduler's pickles (`--dry-run` first), `status`, one rehearsal after
20:00 ET, then reload `com.investyo.lab-scheduler`.
