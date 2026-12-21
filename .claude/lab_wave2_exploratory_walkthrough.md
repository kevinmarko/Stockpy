# Lab wave 2 exploratory additions: walkthrough

Plan: `.claude/lab_wave2_exploratory_implementation_plan.md`. Exploratory only, decides nothing; no
wave-2 read existed and none was run. Defaults changed: none.

## Code

- `scripts/lab_backtest.py`
  - `EXPLORATORY_REVIEW_KEY = "exploratory_design_review"`, `EXPLORATORY_REVIEW_NOTE`,
    `MATCHED_DRAW_HOLD = 63`, `MATCHED_DRAW_TOP_N = 100`, `L11_RANKABLE_ALSO_FROM = "2012-01-01"`.
  - `l7_event_inputs(..., split_cutoffs=True)`: `False` skips `apply_split_cutoffs` (the split check is
    still reported). Every existing caller keeps the default.
  - `l13_no_split_cutoff_schedules`, `l13_design_review_block` (L13 items 1 and 3).
  - `_gross_alpha_vs`, `wave2_lottery_diagnostics` (item 2), wired into L11, L12 and L13; the lottery
    books are held in a local and released after the guard and the diagnostics.
  - `run_l11`: the rankable book (outside `books`, so `arms` and the gate are unchanged) and
    `low_issuance_vs_rankable_equal_weight` (the primary window, which since main's ff7f412cd starts at the first usable year; the registered 2010
    start, mirroring the read's `from_registered_start`; and 2012-01-01, each only when it differs from the
    primary window, so nothing is read twice).
- `validation/lab_issuance.py`: `l11_schedules` / `build_l11_books` also return `rankable_schedule`;
  the registered tails' schedules are unchanged.

## Inertness

`tests/test_lab_wave2_exploratory.py::assert_block_is_inert`: guards (Holm + lottery), the freeze check
and the scheduler's read summary are identical with the block removed or replaced by garbage (run on
synthetic L11, L12 and L13 reads); a source scan finds the key only in `scripts/lab_backtest.py`.

## Lookahead

The no-cutoff pair's test starts from the raw earnings rows and bars (before the split filter): rows
and bars after a cutoff mutated, plus a later 2-for-1 split whose post-split EPS is unadjusted. Fills
up to the session after the cutoff and net returns through it are bit-identical. The same
perturbation changes the registered (cutoff) pair's earlier fills, so the test can see the lookahead.

## Correction to the brief

"alpha_vs_control_bootstrap as L11/L12 already do": L11 and L12 report `beta_alpha` only; no read used
`lab_stats.alpha_vs_control_bootstrap` before. It is added for L13 as asked.

## Second review (2026-12-21)

- `isolated_exploratory` runs every exploratory computation on private copies of its inputs and turns an
  exception (or a result that would not serialize) into `{"status": "unavailable", "reason": ...}`, logged with
  the traceback. The primary read, the 200-book build, the guard and the gate are not wrapped and still raise.
  L11's rankable book moved into `l11_rankable_block`, L13's pair into `l13_no_split_cutoff_block`.
- L13 builds the exploratory pair before the 200 lottery books. Every random draw comes from its own seeded
  generator, so results do not depend on the order.
- L11's `from_registered_start` is marked `same_as` when it is the primary window.
- Synthetic L11, L12 and L13 reads before and after are identical except for that marker.
