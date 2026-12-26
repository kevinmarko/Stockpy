# Test run speedups, part 2: walkthrough

4-core cloud container, one file at a time unless said otherwise.

| Change | Before | After |
|---|---|---|
| `test_lab_forecast_replay.py` | 198 s | 54 s |
| `test_lab_vol_shadow.py` | 101 s | 48 s |
| 9,500 empty tests using `tmp_path` | 43.6 s | 5.9 s |
| `test_bug_hunter.py`, offline marker filter | 44 s | 19 s |
| `test_lab_ml_ranker.py` (two alternating runs each) | 115 s, 95 s | 94 s, 86 s |
| `pr` profile | ran the lookahead files twice | once |

## Checks on the changes
- Fit reuse: F1 and F2 results identical with no reuse, a cold store and a warm one (580 and 144 fits).
- `ml-lookahead` was the only `pr` step running one `network`-marked test. It made no network attempt
  (recorder shown to catch a real one), so the marker was stale and is removed; the test now also runs
  in `slow`. `tests/test_local_ci.py` fails if a network test is added to those files.
- Bug hunter: six breaks planted in `main()`, all caught. The nine verdict tests used to re-implement
  that logic, so none of them could catch one.
- `tmp_path`: its test fails with the override removed.

## One trade to know about
The real `bug_hunter.py --quick` subprocess run is now `slow`: it runs in `pr`, nightly and any
unfiltered run of its file, but no longer in `make ci`.

## Not worth doing
- Item 9 (per-test settings defaults): the whole fixture is 0.21 ms a test, about 2 s of wall time, and
  most of it is the reset that isolates tests.
- Item 11 (cache parsed source): repeats are 79 of 85 parse seconds in the 28 scanning files, but one
  cached copy of the tree takes 1.29 GiB per worker against a 1.25 GiB per-worker budget.
