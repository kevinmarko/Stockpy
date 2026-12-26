# Tests that could not fail: walkthrough

One break planted in production code at a time, the guarding file run, the source restored.
46 breaks planted, 46 caught (one only after its test was tightened); all 47 rewritten acceptance tests
were seen failing.

## Where the old tests contradicted the code
| Old test expected | The code does |
|---|---|
| completeness 100.0 with nothing attempted | `None`, status `unknown` |
| no excursion when the bridge failed | measures it (the bridge no longer gates it) |
| "did not reach evaluation bridge" when disabled | says so only when the evaluation did not run |
| conviction clamped to [0, 1] | stored as given; out-of-range values fall in no calibration bin |

The first three follow the code's own comments and CONSTRAINT #4, so the tests changed, not the code.

## Why the old tests passed
Self-built values; `if key in result` guards; `if frame is not empty` around the only assert; a mock
file name that does not exist; a reference run that skipped because of the first run's saved state.
