# Lab wave-2 scoring guards (implementation plan, 2026-12-17)

Scope: the code half of the three scoring amendments the operator approved on 2026-12-08 ("Approve my
defaults", `docs/experiments/lab_README.md` note of that date, corrected the same day), so they exist,
tested and registered, **before any wave-2 read exists**. Nothing here reads, re-runs or rewrites a frozen
read; L11 to L13 still have no books, so no wave-2 guard line is produced by the pipeline yet. Tier:
"Everything else" (lab validation code). The operator asked for it on 2026-12-16 ("Let's do both") and
told the thread to go on after merging #1714 on 2026-12-17.

## What gets built

1. **Alpha against the control** (amendment (a)), `validation/lab_stats.py::alpha_vs_control_bootstrap`: the OLS
   intercept of the arm's net daily return on the control's over their common finite days, x252, with the 20-day
   moving-block bootstrap of paired days that **refits beta and alpha in every resample** (the correction of
   2026-12-08), one-sided p as rule 7. The point estimate equals `lab_price_books.beta_alpha` (a test pins it).
   No wave-2 group uses it (L11 to L13 keep raw d_t); it is for the first risk-changing group.
2. **Wave-2 Holm family** (amendment (b)), `scripts/lab_guards.py`: `WAVE2_GROUP_FILES` (L11, L12, L13), m = 3,
   alpha 0.05, as its own family; L1 to L8 stay m = 8 and `guard_report`'s default output is unchanged apart
   from additive keys. A group's p is its primary metric's: `primary_read.d_t.p_better`, or
   `primary_read.alpha.p_better` when the read says `primary_read.metric == "alpha_vs_control"`. The reported
   bounds are the corrected ones: within a family <= 5% (Holm), across the two families <= 10% (union bound).
3. **200-draw lottery guard** (amendment (c)), `validation/lab_lottery.py`: the registered table is
   `draw_strategies(WAVE2_SEED, 200)` (L9's grammar, L9's generator, a new fixed seed, repeats skipped; the
   table is pinned by hash and first rows in a test). `wave2_lottery_guard` takes the 200 books, the
   equal-weight control, the window and the group's alpha against equal weight, and returns the 90th percentile
   of the draws' alpha (numpy linear, as L9), the group's percentile rank (share strictly below plus half the
   ties) and the verdict: pass only if the group's alpha is strictly above the p90. L9's registered 20-strategy
   table and every L1 to L8 guard are untouched.
4. **measured / unavailable labels** (amendment (c), last sentence): every guard in `guard_report` carries
   `status` `measured` or `unavailable`; `guard_lines` prints it. A guard with no draw yet (no
   `guard_inputs.wave2_lottery` in the read, fewer than 200 measurable draws, an unmeasurable group alpha) is
   `unavailable`, never "fail".

## Registered choices (a dated note in lab_README before merge, nothing earlier edited)

* **WAVE2_SEED = 2026121601** (L9's seed 2026112509 pattern: date plus a two-digit counter). Chosen now, before any
  wave-2 data exists, so it cannot be picked to flatter a result.
* All 200 draws must be measurable for the guard to be `measured`; the guard never shrinks its sample.
* The group's alpha for guard B is its alpha against `lab/control/equal_weight`, whatever its primary control.

## Files

`validation/lab_stats.py` (alpha bootstrap, `percentile_rank`), `validation/lab_lottery.py` (wave-2 table and guard,
append-only block), `scripts/lab_guards.py` (family, labels, bounds), `scripts/lab_backtest.py` (one line: attach
guards to a wave-2 read too), tests `test_lab_stats.py`, `test_lab_lottery.py`, `test_lab_guards.py`.
**Not touched:** the runner that builds the 200 books for a window, the scheduler, eligibility, the scoreboard,
the registry. Those arrive with each group's books, which need the operator's go-ahead per group.

## Documentation step

`docs/experiments/lab_README.md` (dated note: seed, table, definitions, labels), `docs/experiments/l9_random_lottery.md`
(one dated line: wave 2 has its own 200-draw table; L9's is unchanged), `docs/architecture/validation-and-signals.md`
and `docs/architecture/testing.md`; `.claude/lab_wave2_scoring_guards_{task,walkthrough}.md`. CLAUDE.md unchanged.

## Merge timing

The skill says to hold a lab PR that changes what a pass will freeze past the 02:30 ET pass. This change adds a
`status` key and a bounds line to the guard block that `lab_backtest` attaches to a read; a read frozen on the same
night would carry the new keys. It changes no number, but to keep one night's reads uniform the PR is merged
after the next pass. Verification: the targeted tests plus `make local-ci ARGS="--profile quick"`.
