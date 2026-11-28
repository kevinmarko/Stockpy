# Batch review #10 fixes: walkthrough

Review range: `2e347ee6..153346c8` (#1533–#1541: paper-lab sleeves C1 PRs 1–3, the M1 read, and the rule-study queue). Nothing important was found. Two minor defects and two minor efficiency items were found, all in `execution/lab_sleeves.py` (`LabSleeveStep`). Lab trading starts 2027-01-04, so none of them has affected a trade yet.

## 1. "Targets missing" alert went silent after a sleeve's first fill (fixed)
- **Before:** the push fired only when a sleeve had no target at all. Once a sleeve had filled once, a missing target for a later fill day was hidden: `fill = max(targets)` picked the old, finished fill day and the row read "rebalance done for this fill day". There was no push, and the sleeve skipped its rebalance without anyone being told.
- **Now:** for every sleeve, outside a preview: if today is a fill day (the last session was a signal day for its cadence) and today's target is missing, it pushes once (high) and the row records `targets_missing`. The rest of the step is unchanged.
- **Test:** `test_missing_target_after_the_first_fill_still_pushes` (fails on the old code).

## 2. The last buy of a fully invested plan was all-or-nothing (fixed)
- **Before:** `target_qty = weight × NAV / quote` with weights summing to 1 uses up exactly the sleeve's NAV. Earlier buys were charged at their fill price, so any upward drift left the last name a few dollars short. The whole order was then skipped ("lack of cash"), the plan never reached `done`, and every later cycle re-quoted every name until the next fill day.
- **Now:**
  - A buy short of cash buys the share that fits (`cash_limited`). The `cash_skips` entry records `bought_qty`.
  - A plan whose only remaining orders are such buys, worth at most `CASH_LIMITED_TOL_FRAC = 0.005` of the sleeve's NAV, is `done` with `done_reason: "cash_limited_remainder"`.
  - Anything else keeps retrying as before: a sell, a deferred order, a missing quote, a non-finite NAV, or a larger shortfall.
- **Why not plan at NAV × (1 − buffer):** that would change the registered plan rule (`simulate_book`'s fully invested book) and open a permanent gap against the replay twin. Buying what fits keeps the rule. The residual gap is at most 0.5% of NAV, far inside the 5% tracking-error stop.
- **Tests:**
  - `test_cash_drift_buys_what_fits_then_settles`: buys fill 10 bps worse than the quote.
  - `test_cash_limited_remainder_is_strict`.
  - Both fail on the old code.
  - The existing `test_lack_of_cash_is_skipped_and_recorded` (a large shortfall) still shows the plan not done.

## 3. Blocking I/O in `async def run_lab_sleeves` (fixed)
- The per-sleeve target scan (read and SHA-256 every target file), the supersede pass, the per-fill-day plan and status reads, the push marker and the push itself (`alerting.notify`, a synchronous HTTP POST) now run through `asyncio.to_thread`.
- The supersede pass reads the status file first and skips an old fill day already `done` or `superseded_by`, without reading its plan.

## 4. A busy lab fill day delays the next cycle (documented, not changed)
- **The issue:** about 950 orders at the 60/min lab rate hold the step for up to 0.8 × `PIPELINE_STEP_TIMEOUT_SECONDS`. That happens on the first session of a month, when the weekly, monthly and quarterly arms coincide. Cycles run one after another, so the next main_pipeline cycle starts late. The old docstring's "never delays main_pipeline" was true only within a cycle; it is corrected.
- **Why the quotes stay per-symbol:** a batch quote would make the lab the only sleeve that bypasses the broker's staleness-checked per-symbol quote, and the broker re-quotes at fill anyway.
- **Docs:** RUNBOOK §3.25 has a row for it.

## Docs
- `docs/architecture/execution.md`: LabSleeveStep entry.
- `docs/RUNBOOK.md` §3.25: two rows.
- `docs/experiments/lab_README.md`: dated note on the fidelity criterion "no rebalance skipped for lack of cash".

## Defaults changed
- None. `CASH_LIMITED_TOL_FRAC` is a module constant.
- Paper-lab behavior only. The lab does not trade until 2027-01-04.
