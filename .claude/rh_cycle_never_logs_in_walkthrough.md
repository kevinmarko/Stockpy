# Walkthrough: the pipeline cycle never logs in to Robinhood (2026-12-21)

## Why
`ROBINHOOD_AUTO_REFRESH_ENABLED=true` on the live Mac made every pipeline cycle with a snapshot
older than 20 h start a device-approval login: a phone prompt, then the cycle blocked for
`RH_LOGIN_DEADLINE_SECONDS` (180 s) when nobody tapped. #1742 limited those logins to one
unanswered attempt per trading day, after the scheduled login time. The operator asked for the
cycle never to log in at all.

## Change
- `pipeline/production_steps.py::AsyncDataFetchStep` calls
  `main_orchestrator.fetch_account_snapshot(allow_live_fetch=False)`. It was the only daemon-cycle
  caller left on the default. The rest of the cycle either reuses `ctx.snapshot` or already opts
  out (`desktop/daemon_runtime.py`).
- With `allow_live_fetch=False`, `fetch_account_snapshot` returns the best cached snapshot, stale
  or not and with its true age. It raises only when no cache exists, and the step already handles
  that (positions `None`, held symbols missing from the universe for that cycle).
- The daemon still logs in through the scheduled login (`maybe_run_scheduled_robinhood_login`) and
  Settings → Brokers → Refresh. Both use `force=True`, which `allow_live_fetch` never blocks.
- The `ROBINHOOD_AUTO_REFRESH_ENABLED` description says the cycle ignores it. It still governs the
  non-forced callers outside the cycle.

## Tests
- `tests/test_production_steps_universe.py::TestDataStepNeverLogsIn`
  - `test_step_asks_for_cache_only`: the step passes `allow_live_fetch=False`.
  - `test_stale_cache_with_auto_refresh_on_starts_no_login`: the real `fetch_account_snapshot`,
    with the setting on, a weekend-stale cache and 10:14 ET on a trading day (the #1742 gate alone
    would allow a login). No login starts, and the stale holdings still reach the cycle.
  - Both fail with the old call (checked by reverting the one line).
- Three test fakes that took no arguments (`lambda: None`) now take `**_kw`.
- The `scripts/step5_4_verify_cycle.py` wrapper test's comment is updated. That wrapper stays a
  second guard.

## Defaults
None changed.
