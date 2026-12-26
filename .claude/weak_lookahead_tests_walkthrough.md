# Weak lookahead tests: walkthrough

One leak planted at a time, the guarding test run, the source restored.

| | caught | not caught |
|---|---|---|
| Audit, before (44 leaks) | 30 | 14 |
| After (49 leaks) | 47 | 2 |

The two not caught are expected: the pairs warm-up-mask test guards only the mask, and
`test_validation_aroon_registry.py` is not a lookahead test (the bar-store test now catches that leak).

## Why tests missed
- A future so extreme that a fitted parameter came out unchanged.
- A lambda replaced a class; the resulting error was swallowed and looked like the expected empty result.
- Both runs given identical input.
- Indicators computed on data already cut to T.
- A rule floor (L5 holds at least 50 names) larger than the test universe.
- A fixed July date that had aged out of the window a wall-clock bug would use.

## Found in production code, not changed
`data/sector_selection_heat.py::_review_channel_ever_observed` is an all-time check by design. When a past
`as_of` is replayed, a comment archived later turns `review_volume` from NaN into 0.0 and clears the
`review_unavailable` label. `news_volume` and `shf` are unchanged, and the only caller in the repo is the
live pipeline, where no later rows exist.

## Not checked
The network-marked pairs test (live Yahoo data). About 101 other files with lookahead-named tests.
