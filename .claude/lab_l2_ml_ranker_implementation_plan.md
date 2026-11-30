# Lab L2 (ML ranker): implementation plan

Branch `lab-l2-ml-ranker`. Operator OK to build: 2026-11-30. **HOLD: the operator
reviews the method before merge** (a merged L2 is frozen by the next nightly
`scripts/lab_scheduler.py` pass and a frozen read is never re-run). Merge only
after #1575, #1568 and #1567.

## Order of work

1. **Pre-register first.** Append the dated 2026-11-30 note to
   `docs/experiments/l2_ml_ranker.md` with every reading of the registration the
   code depends on (features and their windows, the label and its end t1, the
   blend, the model's fixed hyperparameters, the quarterly walk-forward with the
   one-month purge, the IC gate's statistic and bar, fit diagnostics with honest
   n_trials, fail-closed rules, the start rule, the paper condition, no model
   registry write). Committed on its own, before any code.
2. `validation/lab_ml_ranker.py`: pure functions (features, labels, panel, blend,
   fit, walk-forward, IC gate, CPCV diagnostics, books, coverage). Raises
   `L2DataError` / `L2FitError`; never logs-and-continues.
3. `data/sneqr_quality_facts.py`: extract the pure `sneqr_quality_frame(facts)`
   from `fetch_sneqr_quality_facts` (identical output), so L2 reads L3's exact
   ratios from a payload its strict fetcher obtained.
4. `scripts/lab_backtest.py`: one appended L2 block (`STUDIES`, `STUDY_FILES`,
   `DEFAULT_STARTS`, `COVERAGE_STUDIES`, `l2_universe`, `edgar_fetch_l2_facts`,
   `read_l2_fundamentals`, `l2_input_problems`, `run_l2`, the text lines) plus
   three small hooks (`summary_lines` x2, `main` dispatch).
5. Wiring: `scripts/lab_scheduler.py` (GROUP_ORDER, from2009 bars, `l2_facts`
   cache), `scripts/lab_sleeve_build.py` (family `l2`, ARMS, loader, rehearsal),
   `execution/lab_sleeves.py` (CADENCE), `execution/lab_eligibility.py`
   (`LIVE_GROUPS`, `DAY_AFTER_FREEZE_GROUPS` with #1568's helper functions copied
   byte for byte, `EXTRA_GATES` with the strict IC check), `execution/lab_registry.py`
   (paper condition, operator-OK reason cleared).
6. Tests (below), then the docs step, then the gates.

## Tests (every registered rule pinned)

- `tests/test_lab_ml_ranker.py`: constants; each feature's definition and minimum
  counts; label and t1; book-to-market point in time (scalar and vectorized
  equal); quality equals L3's composite; eligibility and blend signs; retrain
  days; the one-month purge on every fit and at the cut-off boundary; the arms'
  top fifth; determinism; **lookahead perturbation**; Newey-West against the
  formula and statsmodels; the IC gate's two conditions, strict bar,
  unmeasurable months, registered end; CPCV purging (zero overlapping training
  rows) and a leaky splitter failing closed; the one-trial DSR equal to
  `deflated_sharpe_ratio` with its correction on; every fail-closed path.
- `tests/test_lab_backtest_l2.py`: the runner (coverage pass computes no label
  or fit; the frozen read's fields; exit 1 and no frozen file on each fail-closed
  path; the strict EDGAR fetcher; the scheduler's argv).
- `tests/test_lab_sleeve_build_l2.py`: live/backtest parity bit for bit, live
  lookahead, partial fetch, eligibility (IC gate, day-after-freeze start, moved
  reads), a builder pass.
- Existing tests updated: eligibility ARMS, scheduler trigger order, rehearsal,
  experiments status reason; webapp mock's L2 scoreboard row.
- Mutation proofs: each rule mutated in place, the pinning test shown failing,
  the file restored (table in the walkthrough).

## Documentation step

- `docs/experiments/l2_ml_ranker.md` (the dated note, step 1).
- `docs/experiments/lab_README.md`: index row and a dated note.
- `docs/architecture/validation-and-signals.md`: the L2 paragraph.
- `docs/architecture/testing.md`: the three test files.
- `.claude/lab_l2_ml_ranker_{implementation_plan,task,walkthrough}.md`.
- No CLAUDE.md change (no rule, command or top-level fact changes).

## Gates

- Every `tests/test_lab_*.py` plus every test importing a changed module.
- `.venv/bin/python scripts/local_ci.py --profile quick` (ml-audit and
  ml-lookahead forced to run).

## Defaults changed

None. No setting is added or changed. Once merged, the nightly scheduler also
runs L2's coverage pass and read (new work on the operator's Mac: EDGAR
companyfacts for the names ever in the universe, at SEC's rate, cached; about
40 LightGBM fits plus 15 CV fits per read).
