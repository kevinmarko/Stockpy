# The second Mac's nightly ran at background priority (2026-12-28)

**Status: cause reproduced. Installed timer on the Mac Studio no longer sets background priority;
setup steps (`docs/RUNBOOK.md` §5.1b) now remove it; the nightly now prints stacks before a
per-test timeout kills a worker.**

## Symptom

The first nightly run on the Mac Studio (17:40–20:06 ET, commit `1970c0db`) was red. 30,109 tests
passed, but two tests read `worker crashed`, with no traceback:

- `tests/test_validation_sector_quality_rank.py::TestAdapterAgainstRealEdgarData::test_builds_a_real_multiindex_panel`
- `tests/test_refresh_validations.py::TestRunValidations::test_all_registered_adapters_run_end_to_end`

The coverage floor failed too (1%). A timed-out worker takes its coverage data with it, which is
the likely reason; that part was not reproduced.

## Root cause

Neither test was broken. The nightly runs with `--timeout=600 --timeout-method=thread`, and that
method ends the whole worker process, so a slow test looks like a crash. The test runner then hands
the same test to the replacement worker, which times out again.

The tests were slow because the launchd job ran at background priority
(`ProcessType=Background`, `LowPriorityIO` in the plist template). Background priority slows
processor, disk and network. Measured on the Studio, same commit and flags:

| Priority | The two tests together |
|---|---|
| Normal | both pass in 2m59s |
| Background (`taskpolicy -b`) | both fail after 10m07s, `worker crashed` |

At the 9-minute mark both were still downloading SEC company filings. One run at each priority;
which of the two settings matters most was not tested. Another heavy job (a backtest) overlapped
part of the run; its effect was not measured.

## Fix

- A test-only Mac removes `ProcessType` and `LowPriorityIO` from its installed plist. `Nice 10`
  stays. The template keeps both, because on the live Mac the nightly must yield to the daemon
  (`tests/test_launchd_plist_process_types.py`,
  [`daemon_background_qos_2026_12.md`](daemon_background_qos_2026_12.md)).
- `scripts/local_ci.py`: the nightly step adds `-o faulthandler_timeout=570`, so the log shows
  where a test was stuck 30 seconds before it is killed.

If the mini's own nightly timer is ever turned back on and shows `worker crashed` on a network
test, check this first.
