# Nightly local CI red on three platform/timing tests (2026-11-28 and 2026-11-29)

**Status: fixed (test-only, 2026-11-30).** No production code changed and no production bug
was found. The fix has not been run on the Mac yet: the first nightly after the merge is
the check.

The Mac nightly (`scripts/com.investyo.nightly-local-ci.plist`, macOS arm64, full suite,
`pytest -n 2 --dist loadgroup --timeout=600`, Python 3.12) failed the same three tests two
nights in a row. All three passed on Linux, alone and in the full suite.

| Test | Failure on the Mac | Cause |
|---|---|---|
| `tests/test_signals_sweep_operator_decisions.py::test_names_with_a_market_cap_are_bit_identical_to_before` | digest `eebeb0ed…` instead of `fdb80b7c…`, **also when run alone** | exact sha256 over `float.hex()` of numpy results; the last bit depends on numpy's CPU code path |
| `tests/test_daemon_runtime.py::TestShutdownWaitsForInFlightRun::test_shutdown_poll_loop_does_not_overshoot_a_small_timeout` | `elapsed < 0.08`: got 0.2032 (11-28), 0.1999 (11-29) | wall-clock bound; the OS woke a 0.01 s sleep about 0.2 s late |
| `tests/test_daemon_runtime.py::TestScheduledRobinhoodLogin::test_wait_out_interval_runs_the_hook_and_keeps_the_same_deadline` | `hook.call_count >= 2`: got 1 | same: real 0.05 s waits inside a real 0.3 s interval |

## 1. The multifactor digest is platform-dependent

#1506 (2719bc0c) pinned "names with a market cap score bit-identically to before the change"
as one sha256 over `float.hex()` of every factor value and score of 33 names. That only works
on a machine whose numpy rounds every last bit the same way as the one that made it. The
values come from pandas/numpy `mean`, `std`, `log` and `tanh`, whose vectorized loops differ
between x86_64 (AVX2/FMA3/AVX-512) and arm64 (NEON). On the Mac that changes some last bits,
so the hash changes, even with the test run alone.

Shown on one Linux machine, no Mac needed:

* With numpy's default dispatch the live run still hashes to the pinned `fdb80b7c…`, so the
  current code reproduces the pre-change numbers exactly on Linux.
* With `NPY_DISABLE_CPU_FEATURES="AVX512F AVX512CD AVX512_KNL AVX512_KNM AVX512_SKX
  AVX512_CLX AVX512_CNL AVX512_ICL AVX2 FMA3"` the digest becomes `37e6265b…`. 13 of the 198
  values move, by at most 5.6e-17 (2.5e-16 relative), and every explanation string stays
  the same. This is the Mac failure on a different code path.

**Fix.** The pre-change numbers themselves are now a golden file,
`tests/fixtures/multifactor_capped_pre_change_golden.json`, captured on Linux where the live
run reproduces the old digest. The test compares value by value with
`np.testing.assert_allclose(rtol=1e-12, atol=1e-12)` and keeps exact equality for the
explanation text and the name list (`len(capped) == 33` stays). A new test,
`test_pre_change_golden_is_the_pinned_pre_change_output`, re-hashes the golden file and
requires the original digest `fdb80b7c…`. That check involves no numpy math, so it holds on
every platform and proves the file holds the numbers #1506 pinned.

**Why that tolerance.** Rounding every input column of the fixture by up to ±4 ulps (300
random trials) moved no value by more than 2.7e-14 absolute, or 1.6e-12 relative. The largest
relative move is on the smallest value, a score of 0.0044. So `rtol=1e-12` alone (atol 0) is
**not** enough for ulp-level noise. `atol=1e-12` is about 40 times the worst absolute noise
seen. A real change to the multifactor math moves these values by 1e-3 or more, and a 1e-9
shift of one value fails the test. The explanation strings round to 1-3 decimals, and every
rounded value is at least 1e-5 from a rounding boundary, so last-bit noise cannot change them.

## 2. and 3. The OS woke timed sleeps about 0.2 s late

**The 0.2 s is not an overshoot in `shutdown()`.** `OrchestratorDaemon.shutdown()`
(`desktop/daemon_runtime.py`) has no 0.2 s constant, sleep or join on this path:

* the timer-thread join is skipped (no timer thread with the test's settings) and is
  budgeted inside `timeout` anyway;
* the in-flight poll sleeps `min(0.1, remaining)`;
* the history-write poll sleeps `min(0.05, remaining)`;
* `self._lock` is held only for short dict updates.

With `timeout=0.01` the method asks for exactly one 0.01 s sleep. The bug the test was
written for (PR #536 review: a flat 0.1 s slice) would show up as ~0.1 s, not 0.2 s.

**Both failures fit one cause.** Every timed sleep or wait returned about 0.2 s late:

* Test 2: one 0.01 s sleep returned at ~0.20 s. That matches 0.1999 and 0.2032.
* Test 3 (0.3 s interval, 0.05 s waits): the first wait returned at ~0.2 s, with 0.1 s still
  left, so the hook ran once. The second wait returned at ~0.4 s, past the deadline. That is
  exactly `call_count == 1`.

The nightly runs under launchd as `ProcessType=Background` with `Nice=10`. macOS gives
background-QoS processes large timer-coalescing leeway, and on Apple silicon runs them on the
efficiency cores. When the same tests run alone from a terminal (normal QoS) they pass.
(2026-12-07: the QoS effect itself is now measured on the Mac, a 0.2 s sleep overshooting ~84 ms
under `taskpolicy -b`: `daemon_background_qos_2026_12.md`. The nightly stays Background.)
**Not verified on the Mac.** To check it there, compare
`taskpolicy -b python3 -c "import time;t=time.monotonic();time.sleep(0.01);print(time.monotonic()-t)"`
with the same command without `taskpolicy -b`.

Plain CPU load does not reproduce it on Linux. 15 runs with 16 CPU burners on 4 cores, and
8 runs with all of them pinned to one core with 12 burners, all passed. Linux wakes sleepers
promptly. A pytest plugin that makes every timed `time.sleep` / `Event.wait` return 0.19 s
late reproduces both Mac failures exactly (`0.2003 < 0.08`, `1 >= 2`).

**Fix.** Both tests now use a fake clock, `tests/test_daemon_runtime.py::_TestThreadClock`.
It is patched in as `desktop.daemon_runtime.time`. On the test's own thread, `monotonic()`
moves only when that thread's `sleep()` is called; that call returns immediately and is
recorded. Every other thread (the run thread, threads left over from earlier tests) gets the
real `time`.

* Test 2 asserts on the sleep slices `shutdown(timeout=0.01)` asks for: at least one slice,
  none longer than 0.01 s, and 0.01 s in total. It also checks the run is still in flight.
  The run is now held by an `Event` until the end of the test, not by a 0.5 s timer that a
  slow machine could outlast. Reverting the clamp to a flat `time.sleep(0.1)` fails the test
  (`max(sleeps) == 0.1`).
* Test 3 drives `_wait_out_interval(0.5)` with a fake `_wake_event.wait` that advances the
  clock by its timeout. The times are binary-exact (0.5 s interval, 0.125 s slices). It
  asserts each wait is sized from the one entry deadline (`[0.5, 0.375, 0.25, 0.125]`), that
  the hook runs after each early wake (3 calls, at +0.125/+0.25/+0.375), and that the total
  is 0.5. Restarting the deadline after the hook fails the test (a bounded fake wait stops
  the loop at 50 calls).

Under the late-timer plugin plus 16 CPU burners, the old tests failed 10 of 10 (5 runs × 2)
and the new ones passed 10 of 10. Without the plugin, under 16 burners, the new ones passed
20 of 20.

## Files
* `tests/test_signals_sweep_operator_decisions.py`, `.gitignore` (un-ignores the golden file),
  `tests/fixtures/multifactor_capped_pre_change_golden.json` (+ `tests/fixtures/README.md`)
* `tests/test_daemon_runtime.py` (`_TestThreadClock`, the two rewritten tests)
* PR artifacts: `.claude/fix_nightly_platform_timing_tests_{implementation_plan,task,walkthrough}.md`

## Follow-up: two more clock-dependent tests (nightly 2026-12-25)
The nightly of 2026-12-25 was red on two tests; neither is a product defect.

* `test_production_steps_fmp_earnings_refresh.py::TestRefetchHoursHelper::test_read_failure_falls_back_to_the_refresh_cadence`
  got 6.34 h instead of 12 h. It ran at 22:20 ET on a Friday, when the weekend rule rightly shortens the allowed age. It was
  the one test of its group without the `store` fixture that pins a weekday night. It now uses it.
* `test_daemon_runtime.py::TestTimerThread::test_interval_triggers_run_when_inside_extended_hours` waited 3 s for a run due
  after 1 s, on a Mac whose suite took 2 h 45 min that night. That cause is inferred from the load, not reproduced on the Mac.
  It and its two siblings now wait up to 30 s; the poll still returns as soon as the run appears.

With a Friday-night clock and a timer thread woken 3 s late, the old versions failed and the new ones pass.

## Follow-up: two date bombs found by running the suite on a later clock (2026-12-26)
Found by running the offline suite (`-m "not network and not slow"`) with the process clock moved to Friday
2027-01-08 20:30 ET (`time-machine`, ticking). Both passed on the day they were found; neither is a product defect.

* `test_fmp_pr6_analyst_grade_counts.py` passed a fixed `as_of` of 2026-12-31 while its rows are stamped with the wall
  clock, so the rows would count as future data: two tests would have failed from the evening of 2026-12-30 ET.
  `as_of` is now one day after "now".
* `test_lab_vol_shadow.py` drives nights in January 2027, but the stage takes `max(real clock, scheduler.now_utc)`:
  six tests would have failed from 2027-01-07 09:30 ET. An autouse fixture now pins the real side to the past. No test
  covered the real-clock guard itself (every night was in the future), so one was added.

To repeat such a run, note that files written during it keep real mtimes and subprocesses (`bash`, `find -mmin`) keep
the real clock. On a clock 13 days ahead those two effects produced 60 of the 68 failures, all false.

## Follow-up: nine more date bombs (2026-12-27)
Found by running the offline suite on three later clocks (March 2027, November 2027, January 2028). Each test pinned one
clock (its data or an `as_of`/`today` argument) while the code under test still read the wall clock. Test-only fixes; no
assertion changed.

| Would have failed from | Test file (tests) | Unpinned clock, now pinned in the test |
|---|---|---|
| 2027-01-21 | `test_research_diagnostics.py` (1) | `build_signal_influence` without `now` |
| 2027-02-02 | `test_catalyst_calendar.py` (1) | `cc.market_today` (the CLI takes no date) |
| 2027-02-23 | `test_pilots_forecasts.py` (2) | `forecast_tracker.datetime.now` (skill and coverage windows ignore `as_of`) |
| 2027-05-25 and 05-26 | `test_rule_study_report.py` (2) | `rpt._today_et`: the studies reach their 26-week hard stop |
| 2027-07-19 | `test_replay_limit_entries.py` (2) | `data.historical_store._now_et` (`run(today=...)` does not reach the store) |
| 2027-12-01 | `test_naive_gate_significance.py` (1) | `forecast_tracker.datetime.now` (the covered-symbols window) |

Order-dependent failures from the same cause: an unpinned `rpt.main()` past a hard stop writes a frozen read under the
run-wide `OUTPUT_DIR`, and every later test then sees that study as frozen (`test_rule_shadow_s5_exit_rules.py`'s
mixed-cycle test and the observed-sessions test fail with it). Three more unpinned calls in `test_rule_study_report.py`
and one in `test_batch_review_15_sleeves_readers.py` did this without failing themselves. The report file now has an
autouse fixture that pins the CLI's date and gives each test its own `OUTPUT_DIR`; the batch-review test does the same.
A serial run of one file can hide this: it depends on which tests share a run.

Repeating the run: `libfaketime` (`faketime -f +<seconds>`) also moves subprocess clocks and file mtimes, which removes
most of the false failures above, but it applies the offset twice to times a test sets with `os.utime`. Keep the clock
plugin in a folder of its own on `PYTHONPATH`: a helper script there that shares a standard-library module's name
(`bisect.py`) is imported in its place.
