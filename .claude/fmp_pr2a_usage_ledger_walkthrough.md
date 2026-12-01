# Walkthrough: FMP PR 2a, the byte ledger, bulk-job admission and the plan boost

Plan: `.claude/fmp_bar_store_usage_ledger_implementation_plan.md`, revisions 3, 3a and 3b (revision 3b replaces D1 with the boost pair).
Reference: `docs/FMP_INTEGRATION.md` §13. Operator steps: `docs/RUNBOOK.md` §3.34.

## What it does

- **`data/fmp_usage.py`** keeps an append-only SQLite ledger. `_fmp_get` writes one row per FMP response, recording the bytes, `Content-Length`, status, process label and job id.
- **Usage over the trailing 30 days** = the dashboard anchor (counted in full while it is in force) + ledger bytes after the anchor + reservations not yet released. It is reported as an upper bound.
- **`admit()`** reserves bytes up front, in one `BEGIN IMMEDIATE` transaction, for the largest prefix of symbols that fits all of these:
  - `0.9 × limit − used − 30 × non-job rate`;
  - while a boost is active, `0.9 × base − projected window at the boost's end`;
  - the daily budget (1,500 MB, noon ET to noon ET);
  - the weekly budget (4,000 MB).
- **Bulk jobs run only at night and on weekends**: outside 04:00–20:00 ET on weekdays, any time on weekends, or with `--force`.
- **Releasing reservations**: each job holds a `flock`. A killed job's reservation is released by whichever process next finds its lock free.
- **Runaway cap**: outside a job, a process label may pull at most 500 MB/day of EOD bars. The non-job path fails open with an ERROR log when the ledger cannot be read, so the daemon's bars are never stopped by a broken meter.
- **Plan boost**: `FMP_PLAN_BOOST_MB` and `FMP_PLAN_BOOST_UNTIL`. `limit_mb()` returns base + boost before `until` and the base after it, with no setting to edit.
- **Client fixes**: an HTTP 400 is an error; the static Starter capability table skips endpoints the plan doesn't include; batch quotes are fetched one by one; the economic calendar is US-only; the beta cache is per ET day.

## Coordinator review and the batch review (2026-12-01)

Coordinator changes:
- The non-job rate needed a full day of ledger before any job could be admitted. That would have refused every job on the evening of deployment.

Opus batch review (`msgbatch_01PuFrrUDHCe2s53LMJgjBHR`, $1.64). Each finding below was checked against the code before fixing.
- **Important, fixed.** The boost-end projection counted every weekly re-anchor in full, which would have refused every job for the rest of December. The anchor now counts there only when the ledger does not cover `until − 30d`.
- **Important, fixed.** `Job.close()` settled the job from ledger rows only, so bytes from dropped rows vanished. Close now books the difference as one `reconcile` row.
- **Minor, fixed.**
  - A job's requests now fail closed when the quota stop cannot be read.
  - Under one day of ledger, the rate is measured over the daemon's active hours only, so a mostly-night span cannot under-state it.
  - An anchor taken before the ledger started has its gap filled at the non-job rate, labeled as an estimate.
  - Housekeeping now runs on a background thread.
  - A beta computed before 16:30 ET is reused only until the bar is final.
  - When FMP filters the economic calendar by country, `n_without_country` is labeled a lower bound.
  - The plan's 40,000 steps are marked superseded.
- **Checked, not defects.**
  - Batch quotes: `is_endpoint_out_of_plan` does read `NOT_IN_PLAN_PATHS`.
  - `fetch_realized_volatility`: no code references it; the docstring already says it was deleted.
- The webapp mock's Feature Flags list was missing the six new settings, which failed `test_mock_ts_feature_flags_parity`. They are added and marked safety-critical. Browser-checked in mock mode.

## Defaults changed

- The meter is on.
- `FMP_PLAN_30D_LIMIT_MB` 20000; daily and weekly bulk budgets 1500 and 4000 MB.
- `FMP_PLAN_BOOST_MB` 0 and `FMP_PLAN_BOOST_UNTIL` None (no boost).
- Bulk hours are 20:00–04:00 ET on weekdays and any time on weekends.
- 500 MB/day EOD cap per label outside a job.
- An HTTP 400 is an error. Endpoints not on the plan are skipped without a request. Batch quotes are fetched one by one. `income-statement-ttm` is no longer called. The economic calendar is US-only. Beta is cached per ET day and session state.
