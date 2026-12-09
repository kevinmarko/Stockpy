# Lab sleeves: 5% relative rebalance band (option B)

## Context

On every fill day the lab sleeves (`execution/lab_sleeves.py`) move every kept name exactly to its target. The target is weight × NAV / quote, and the backtest `simulate_book` does the same. Since NAV and prices drift, nearly every kept name picks up a small "dust" adjustment.

On 2026-12-09 that came to 459 orders worth about $114 in total. It also caused cash-skip starvation: the sleeves are fully invested (free cash about $6), so buys late in the alphabet (V–Z) were skipped while dust trims were still settling.

The operator chose **option B with a 5% band**: skip a kept name's adjustment when it is under 5% of that name's target position. This is paper-only and applies to all lab sleeves. It is an execution-tolerance amendment: targets, arms, gates, statistics, backtest and replay twin are unchanged.

A simulation on today's data cut 470 orders to 47, with $0 unfunded.

## Design

### `execution/lab_sleeves.py`

1. Add a module constant `REBALANCE_BAND_FRAC = 0.05`.
   - It is a constant, not a runtime setting. A lab method changes only through a dated lab_README amendment, never through a flag.
2. New signature: `remaining_orders(target_qty, held, prices, *, free_cash=None, band_frac=REBALANCE_BAND_FRAC)`. Each name falls into one of four classes.
   - **Entry** (held ≈ 0, target > 0) and **exit** (target ≈ 0, held > 0): always trade, as today.
   - **Kept, out of band** (|target − held| ≥ band_frac × target): trade, as today.
   - **Kept, in band**: skip, with one exception.
   - **Funding trims (the exception):** a plain band would starve entries, so trims fill the gap.
     - Shortfall = must-buy notional − must-sell proceeds − free cash. Unknown or NaN free cash counts as 0, so it fails toward funding entries.
     - While the shortfall is above 0, add in-band *trims* (sells down to target), largest notional first, until it is covered.
     - In-band *top-up buys* are always skipped.
   - The existing QTY_TOL and NOTIONAL_TOL floors still apply first.
   - Output order is unchanged: sells first, then buys, each side sorted by symbol.
   - Notional uses the same price as today. An unknown or non-finite price counts as infinite notional, so that name is never silently skipped.
3. In `LabSleeveStep`'s fill path, compute `free = equity - sum(mv.values())` **before** the call and pass `free_cash=free`.
   - That expression exists today at about line 658, just after the call; move it up.
   - The cash checks, `cash_skips`, the partial "fit" buy and `_cash_limited_remainder` are unchanged.
4. The `--preview` path uses the same function, with free cash from the same source, so preview matches the fill.
5. Text updates:
   - New plans' `"rule"` string: "target = weight x NAV / quote at plan time; entries/exits always traded; kept names traded only when off target by ≥5% of target (in-band trims added only to fund entries)".
   - Module docstring: replace "every name rebalanced" with the same wording.
   - Plans already frozen keep their old string. It is a description only.

### Tests (`tests/test_lab_sleeves.py`)

- **Existing tests:**
  - `test_plan_targets_and_remaining_orders_pure` keeps passing: A's change is 60% of target, so it trades.
  - `test_next_fill_day_resizes_kept_names...` changes are far outside the band. Re-run it, and adjust it only if needed.
- **New pure tests:**
  - An in-band kept name (both up and down) is skipped.
  - A name exactly at 5% trades.
  - An entry and an exit always trade, even when tiny.
  - A shortfall adds in-band trims, largest first, and stops once covered.
  - `free_cash=None` or NaN is treated as 0.
  - An in-band top-up buy is never added.
  - Order is still sells first, then by symbol.
  - An unknown price is not skipped.
- **New step test:** a fully invested sleeve with one new entry and in-band kept names.
  - The entry fills.
  - Only the trims needed to fund it are sent.
  - There is no cash skip.
  - The plan finishes.
- **Dust regression:** 20 names, each within 1% of target → zero orders.

### Docs

- `docs/experiments/lab_README.md`: an append-only dated note, "2026-12-09 (Operator decision of 2026-12-09)".
  - What changes: the paper execution tolerance.
  - What is unchanged: targets, arms, gates, statistics, the backtest, the replay twin and the safety stops.
  - Disclose:
    - expected tracking error of about 0.07% a year, against the 5% tracking-error stop;
    - the replay twin does not model the band;
    - it reduces the V–Z cash-skip starvation;
    - L7's book is still building, so entries dominate there.
- `docs/architecture/validation-and-signals.md` (lab section): add one sentence on the band.
- `docs/architecture/testing.md`: list the new tests.
- `.claude/lab_sleeve_rebalance_band_{implementation_plan,task,walkthrough}.md`.

## PR

- Branch `lab-sleeve-rebalance-band`.
- PR template headings: Summary, Domain touched, Test plan.
- **Defaults changed:** lab paper fill behavior (the 5% band). No real-money, Robinhood or queue settings are touched.
- It affects only the daemon's `LabSleeveStep`, not the nightly freeze or eligibility, so it may merge at any time.
- Deploy only with the operator's explicit OK for that deploy, and not 08:35–08:55 ET.

## Verification

- `pytest tests/test_lab_*.py tests/test_pilots_lab_scoreboard.py -n 6`: zero failures.
- `make local-ci ARGS="--profile quick"`: green. Paste the table into the PR.
- After a deploy (with OK), on the Mac, read-only: `scripts/lab_sleeves.py --preview`. The next fill day's order count should be in the tens, not hundreds. Check order counts and sizes only; no treatment-vs-control numbers (no-peek).
