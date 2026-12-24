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
Amended 2026-12-23 after a Fable review of the text above, still before any result:

- `har_t_test`'s own p is two-sided. Take its `t` and `dof`: `p_one = StudentT(dof).cdf(t)`; pass when
  `p_one <= alpha / m`. A NaN `t` fails. (One-sided 0.05 is laxer than a two-sided DM test at 0.05.)
- `d` uses exactly the scored pairs behind the medians (after the `min_price` and positive-price filters), one per day.
- No-skill cases, 4 models per cell, h = 10 and 30, n = 60h days, 2,000 cells per setting, fixed seed, daily returns
  i.i.d. normal and GARCH(1,1) with Student-t(5) shocks:
  A. *Exact boundary*: model error = |x'|, the overlapping h-day log return of an independent path of the same
     process, so E[d] = 0 and d carries the full overlap.
  B. *Naive plus noise*: noise sd 0.25, 0.5, 1.0 x the h-day return sd, i.i.d. and AR(1) 0.9 across days.
- Bar: the share of cells admitting any of the 4 models is **<= 7.5%** for conditions 1+3 alone **and** for the full
  rule, in every setting. Report the old rule's share next to it and the new rule's power for real skill.
- If it fails, alpha is not tuned to pass: the rule is reconsidered and the change noted here.

### First run: failed, rule reconsidered (2026-12-23)
Seed 20261223, 2,000 cells: 27 of 28 no-skill settings were at or under 7.4%, but the exact boundary at h = 10 with
GARCH-type returns admitted 19.2% of cells. Cause: volatility clusters for months, so `d` is correlated over far more
than the h days of overlap, and B = n // 2h assumes it is not. Alpha is unchanged. **Correction, written before the
second run:** the test's dependence length is `max(h, 60)` trading days (a quarter; `VOL_CLUSTER_DAYS`), so
B = n // (2 x max(h, 60)) and at least 240 daily pairs are needed. The second run uses a new seed (20261224) and the
same cases and bar.

### Second run: passed
Seed 20261224, 2,000 cells. Worst no-skill share with the test 5.7% (bar 7.5%). Share of no-skill cells admitted:

| No-skill case | Old rule | New rule |
|---|---|---|
| Exact boundary (as accurate as naive, no better) | 78% to 81% | 4.0% to 5.7% |
| Naive plus small persistent noise (0.25 sd) | 31% to 63% | 0.4% or less |

Power, new rule: a model that removes 10% of the move is admitted in 32% to 94% of cells, 20% in 84% to 100%.
Reproduce: `python scripts/naive_gate_null_check.py`.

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
