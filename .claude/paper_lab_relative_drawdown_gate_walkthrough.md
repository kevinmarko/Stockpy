# Paper-lab relative drawdown gate — walkthrough (2026-11-27)

Operator: "just fix that". It follows the heads-up after kevinmarko/Stockpy#1527: the lab gate's "max
drawdown < 30%" over 2005–2026 includes 2008, when SPY fell about 55%.

## Problem

Rule 4 gives an arm paper cash only if its backtest passes the harness gate:

- DSR > 0.95;
- net Sharpe > 0.5;
- max drawdown < 30%.

Nearly every long-only stock book falls more than 30% in 2008. That includes the equal-weight and
random controls, raw momentum, low-vol and value. Since #1527, a failing primary control also stops
its group, so the equal-weight control alone would block L5, L6 and L8.

## Fix (lab gate runs only)

`scripts/lab_backtest.py::lab_gate_verdict` reads the harness summary as follows:

- **Unchanged legs:** DSR and Sharpe, plus the stress and coverage flags (not False).
- **Drawdown leg:** passes if either
  - the **harness max DD is under 30%** (unchanged), or
  - the **arm's window max DD is within 15 points of SPY's on the same days** (new). Fifteen points
    matches the lab's paper safety stop.
- **Fails closed:** with no SPY, or fewer than `MIN_OBS` common days, the relative leg is `None` and
  only the 30% leg counts.
- **Recorded beside the verdict:**
  - `harness_deployable`, the plain harness verdict;
  - `drawdown_window` and `benchmark_drawdown` (negative fractions);
  - `drawdown_absolute_pass` and `drawdown_relative_pass`.
- **Wiring:**
  - `main()` builds SPY's daily return from the calendar series every run already loads, and every
    study's `gate` closure passes it on.
  - L9's gate count reads `deployable`, so it follows the same rule. Its basis text is the shared
    `validation/lab_stats.py::LAB_GATE_BASIS`.
  - The terminal read prints both legs, e.g. `max DD 18.00% [below 30%: yes; window DD -4.19% vs SPY
    -32.90%: within 15 points]`, from a synthetic run.

`validation/thresholds.py` and the main `STRATEGY_REGISTRY` deployability gate are **not changed**.

## Pre-registration

Dated notes are appended to lab_README and to L1, L3, L5–L8 and L9. They record:

- The timing: before any lab return was computed. Today's coverage passes computed no return, d_t or
  gate, and the reads start 2026-12-07.
- The caveat for a group whose read was already frozen.
- The Sharpe leg, as a disclosed open question that is not changed here. Over 2005–2026 a long-only
  equal-weight book may earn under 0.5.

## Verification

- `tests/test_lab_backtest.py`: 33 tests, 13 of them new.
- Lab and paper-lab family: 356 passed.
- Mutation check: a 0-point margin fails the within-15-points case.
- Synthetic end-to-end read prints both legs.
- `local_ci --profile quick`: in the PR.
