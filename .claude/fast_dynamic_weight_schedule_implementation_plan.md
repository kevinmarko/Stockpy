# Speed up the validation refresh: compute the dynamic-weight schedule once, not per date

## Context

The full `refresh_validations` run the operator launched from the webapp at 14:02 is still running 2.5+ hours later. Per-strategy timings from its job log (`~/.stockpy_local/output/gui_commands/job-12aa61ff.log`):

| Step | Time |
|---|---|
| Startup and data download | 11 min |
| `forecast_direction_arima_hw` | 26 min |
| `lgbm_ranker` | 11 min |
| `paper_rules_family` | 31 min (its 9 siblings reuse it, 0 min) |
| **`signal_replay_weighting_dynamic_ic`** | **69+ min and still running** |
| The other 23 strategies | ~0–2 min each |

The weighting step is the biggest and the easiest to fix exactly.

**Why it is slow.** `validation/dynamic_weights_replay.py::build_dynamic_schedule` does the following for each of ~5,000 replay dates:
1. It rebuilds a long-format panel slice (`_long_slice`: ~14 modules × ~135 dates × ~100 names).
2. It calls `signals/dynamic_weights.py::module_ic_stats`. For every module, that pivots the slice back to wide, recomputes forward returns, and recomputes ~135 daily rank ICs.

A panel day's IC depends only on that day's scores and its horizon-later usable close. It is identical for every later `as_of`, so the same ~135 ICs are recomputed ~135 times per module.

The queued ablation run spends that same hour again.

## Change (PR `fast-dynamic-weight-schedule`): exact rewrite, same outputs

**1. New helper in `validation/dynamic_weights_replay.py`: `_precompute_daily_ic(module_raw, closes, horizon, min_cross_section)`.**
- **Inputs:** the existing helpers `_usable_closes` and `_forward_returns` from `signals/dynamic_weights.py`, applied once to the full closes.
- **Per-module output, over all replay dates:**
  - the daily Spearman IC, with exactly the arithmetic of `daily_ic_series`: same masking, `ddof=0` std degeneracy guard, average ranks and `den > 1e-12` guard;
  - each date's position in the usable-close index;
  - whether the module has any finite score that day.
- **Refactor, not a copy:** move the per-day IC arithmetic out of `daily_ic_series` into one shared vectorized function (`_rank_ic_rows(S, F, min_cross_section)`). Both the live path and the replay call it, so there is one definition.

**2. `build_dynamic_schedule` per date `d` becomes array slicing instead of recomputation.**
- **Which dates count:** panel dates within the same `[all_dates[lo], d]` slice. A date is included only if its `horizon`-later usable row lies within `closes[lo:d]`, which keeps the existing truncation semantics.
- **Rebuild each module's IC record** from those dates using the shared function and the same fields:
  - `mean_ic` over the last `window` defined days, in the same order;
  - `newey_west_t` and `naive_t`;
  - `n_days`, `n_eff`, `n_matured_days`, `n_undefined_days`;
  - the same `status` branches: `unavailable`, `immature`, `undefined`, `ok`, including `thin_only`.
- **Unchanged downstream:** `compute_weight_multipliers` and the EMA loop.
- **Extracted record builder:** the stat block that turns an IC series into the record moves out of `module_ic_stats` into `_ic_record(ic, n_matured, window, horizon)`. `module_ic_stats` (the live daemon path) then calls the same code.

**3. Keep the old implementation as a test reference.** Move today's per-date loop verbatim into `tests/test_signal_replay_weighting_family.py` as `_reference_schedule`, so equivalence stays provable. Production code keeps one path.

**Exactness target:** the schedule is **bit-identical** (`np.array_equal`, NaN-aware) to the reference. Same values in the same order give the same float sums. If any reduction order differs, the bound is `< 1e-12`, stated in the PR.

No result, gate, default or flag changes. The live `module_ic_stats` output must also stay identical; existing tests cover it.

## Tests

**Equivalence**, in `tests/test_signal_replay_weighting_family.py`, on synthetic panels (`_synthetic_module_panel`):
- the new vs the reference schedule for several horizon/window pairs;
- a panel with undefined days, which skipped days could change: constant-score days and thin cross-sections;
- missing closes and a holiday-like half-empty row (the `_usable_closes` filter);
- a module that is inactive for stretches (the `unavailable` status);
- the start-of-history slice (`lo = 0`).

**Unchanged:**
- the existing lookahead perturbation test (`test_schedule_up_to_d_ignores_everything_after_d`) and every other test in the file;
- `tests/test_dynamic_signal_weights*.py`, which covers the live `module_ic_stats`.

**Timing:** print the before/after on a 1,000-date × 60-name synthetic panel in the PR. No timing assertion, which would be flaky.

## Verification

- Targeted: the weighting test file, `tests/test_dynamic_signal_weights*.py` and `tests/test_validation_signal_replay.py`.
- Then ruff plus `make ci` (one suite at a time), and `make local-ci --profile quick`, with the table in the PR.
- **Real check:** once the current refresh exits, the queued ablation run uses the merged code if the PR has landed. Its `static` and `dynamic_ic` results must match run 2 exactly (Sharpe 0.863 / 0.864, CI [−0.41%, +0.54%]/yr). That is the end-to-end proof, and the run should take minutes, not an hour.

## Docs

- `docs/architecture/validation-and-signals.md` (the replay bullet: the schedule is precomputed).
- PR artifacts `.claude/fast_dynamic_weight_schedule_{implementation_plan,task,walkthrough}.md`.

## Later, not in this PR

These are the next slowest and need profiling first:
- `paper_rules_family` (31 min, likely the point-in-time HMM refits);
- `forecast_direction_arima_hw` (26 min of ARIMA fits);
- the 11-minute data startup.

Also: the GUI job runs with `--workers 1`. More workers would help, but they share the FMP limiter and the 16 GB RAM budget, so that needs measuring, not guessing.
