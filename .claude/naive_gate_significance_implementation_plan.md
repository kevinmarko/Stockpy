# Naive forecast gate: add a significance test (implementation plan)

Written 2026-12-23 ET, **before** any simulation result or live-ledger count for this rule was looked at.

## Why
`compute_naive_gate` admits a model for one symbol and horizon when its median |log error| is 0.5% below
naive's on 60 non-overlapping outcomes. That is a comparison, not a test: sampling noise in a median of 60
outcomes is far larger than 0.5%, so a model with no skill can pass by luck. The operator's 2026-11-25 research
document asked for a Diebold-Mariano (DM) test at p < 0.05.

## The rule (fixed here)
For one (symbol, horizon h) cell a model is admitted when **all** hold:
1. `n_eff >= FORECAST_NAIVE_GATE_MIN_OBS` (unchanged, 60).
2. median |log error| <= naive's median x (1 - `FORECAST_NAIVE_GATE_MIN_IMPROVEMENT`) (unchanged, 0.5%).
3. New. Loss difference per US/Eastern day `d = |ln(model/actual)| - |ln(naive/actual)|`, all daily pairs in the
   gate's existing window, in day order. One-sided test of `mean(d) < 0` with the overlap-robust EWC test already in
   `forecasting/forecast_skill_honest_n.py::har_t_test` (B = n // 2h cosine terms, Student t with B dof).
   Pass when `p <= alpha / m`: `alpha = FORECAST_NAIVE_GATE_MAX_P_VALUE = 0.05`, and `m` = the number of
   blend-eligible, non-retired models in the cell that meet condition 1 (Bonferroni, so the chance that a cell
   publishes *any* unskilled model is at most about alpha). `m` never depends on conditions 2 or 3.
- An unmeasurable p (too few days, zero variance, missing) fails: naive is published.
- `FORECAST_NAIVE_GATE_MAX_P_VALUE = 1.0` skips condition 3 and restores the old rule exactly.

## Acceptance check (fixed here, simulated data only)
No-skill models on the boundary of the null (forecast = naive + small noise unrelated to the outcome, so expected
loss difference is ~0), 4 models per cell, h = 10 and 30, n = 60h days, returns i.i.d. normal and GARCH-type with
Student-t(5) shocks. The share of cells that admit any model must be **<= 7.5%** under the new rule in every
setting (nominal 5% plus simulation and small-sample slack). Report the old rule's share next to it, and the new
rule's power for a model with real skill. If it fails, alpha is not tuned to pass: the rule is reconsidered and the change noted here.

## Known limits
- The gate is re-evaluated daily, so 5% is the chance on a given day, not over years.
- It is per cell: over ~1,000 symbol x horizon cells some unskilled ones still pass. No correction across symbols.
- F1 and F2 (registered methods, January read) do not use this gate and are untouched.

## Files
`forecasting/overlap_robust_test.py` (har_t_test moved, re-exported), `forecasting/forecast_tracker.py`,
`forecasting_engine.py`, `pilots/forecasts.py`, `settings.py`, `shared/env_io.py`, `shared/help_content.py`,
`scripts/{forecast_skill_report,backfill_naive_forecasts}.py`, `api/pilots_api.py`, webapp types/mock/help, tests.
Docs: `docs/architecture/signal-engines.md`, `docs/architecture/testing.md`, `docs/signals/forecast_alignment.md`,
`docs/HOW_TO_GUIDE.md`, settings census files. CLAUDE.md needs no change.
