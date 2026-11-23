# Partial-fetch salvage tests raced a wall-clock timer against the 0.3 s timeout (2026-11)

**Status: fixed (test-only, 2026-11-23).** No product code changed. Found when the
`local_ci.py --profile pr` gate for #1302 failed on a test that change did not touch.

## Symptom
In the full `-n auto` offline step, this test failed:

```
tests/test_partial_fetch_salvage_fixes.py::TestCoverageDistinctUpperBasis::test_case_variants_complete_fund_batch_is_kept
KeyError: 'Fundamentals'
```

It passes alone. In the same test, the log says `fetch_macro_raw` "timed out after 0.3s",
even though that call returns instantly. So the worker had been starved of CPU for more
than 0.3 s.

## Root cause
The fake engines in `tests/test_partial_fetch_salvage_fixes.py` and
`tests/test_partial_fetch_on_timeout.py` stall their batch fetch until `_run`'s
`threading.Timer(0.6, release)` fires. The tests expect the orchestrator's per-task
timeout (`DATA_FETCH_TASK_TIMEOUT_SECONDS`, patched to 0.3 s) to fire first. Then the
batch is cut off and `_salvage_partial` writes the `partial_report` entry.

The two clocks don't start together:
- the Timer starts *before* `asyncio.run(...)`;
- the timeout starts only once the event loop is running and awaits the task.

If setup between the two takes more than about 0.3 s, the stall is released first. The
batch then "finishes" normally, nothing is salvaged, and the report has no entry.

Reproduced deterministically by making the Timer fire at 0.05 s:
- 11 of 27 tests in `test_partial_fetch_salvage_fixes.py` fail;
- 6 of 21 tests in `test_partial_fetch_on_timeout.py` fail.

## Fix
With a sink (the flag-on path), the fake engines now stall until the orchestrator
**closes the sink**. `_salvage_partial` does that as soon as it gives up on a timed-out
batch, so it is the real signal and it can't lose a race. Without a sink (the flag-off
path) nothing closes one, so the Timer still releases the stall. A 10 s deadline remains
as a hang backstop.

After the fix:
- both files pass with the Timer at 0.05 s (27/27 and 21/21);
- both files pass 3 times together under `-n 8` (48 passed);
- the salvage file runs faster alone (7 s instead of 21 s), because the stall ends at the
  timeout instead of waiting the full 0.6 s.
