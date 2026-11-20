# Forecast-ledger honesty (2026-11): implementation plan

Branch `forecast-ledger-honesty`. This is a bug fix plus measurement work, and
part of the already-approved forecasting rebuild
(`.claude/forecasting_rebuild_implementation_plan.md`, F1 follow-up), so it is
allowed under the feature freeze. It changes no skill-weight formula. Those
changes (inverse-error weights, shrinkage) wait for 30 closed paper trades.

## Problems
1. Pending ledger rows of symbols that left the universe are never scored.
   `update_actuals` only runs for the symbols in the current cycle.
2. Rows whose price at forecast origin was under $1 sit in the dollar
   aggregates: inverse-MSE weights, RMSE/MAE, the reliability curve, MC
   coverage and the observability sums.
3. Models are compared on different (symbol, day) rows, which produced
   artifacts like "blends are worse than their components".

## Changes
1. `forecasting/forecast_tracker.py`
   - `MIN_SCORABLE_ORIGIN_PRICE = 1.0` and the reason value
     `UNSCORABLE_ORIGIN_BELOW_MIN`.
   - Two nullable columns, `origin_price` and `unscorable_reason`, added by
     the existing additive migration pattern (`_migrate_add_bound_columns`,
     guarded by `PRAGMA`).
   - `record_forecasts` writes the origin (the naive price, or `origin_price=`)
     and marks sub-$1 rows when it records them.
   - `update_actuals` becomes `plan_actuals` (read-only) plus the write. Both
     accept `bars=`. Sub-$1-origin pending rows are marked, not scored; the
     origin is resolved as own column, then same-cycle naive, then same-day
     naive, then the stored-close proxy.
   - `plan_unscorable_scored` and `mark_unscorable` handle rows scored before
     the rule existed. They set error = NULL, keep `actual_price`, and never
     delete.
   - The `scorable_rows_sql` predicate is appended to every reporting
     aggregate reader. Review fix: not to `get_skill_weights` or
     `naive_gate_stats`, which feed published values.
     It returns `""` on a ledger that has not been migrated.
   - New `matched_skill_vs_naive`. It reuses `compute_skill_vs_naive`, plus a
     `_restrict_to_common_days` helper now shared with `gate_side_by_side`.
   - New `MODEL_MONTE_CARLO_MEDIAN`, which is non-blend and not used in the
     skill arithmetic.
2. `forecasting_engine.py`: `run_monte_carlo(return_median=True)` adds the
   median of the same simulation. The ledger-write region records
   `monte_carlo_median` whenever the MC mean row is recorded. The published
   values do not change.
3. `data/historical_store.py`: `read_stored_bars(symbol, lookback_days)`
   returns the stored rows only, with no network call.
4. New `scripts/score_pending_forecasts.py`.
   - It covers every ledger symbol and takes its bars from stored rows.
   - It is a dry run by default (read-only tracker). `--write` applies it.
   - Synthetic gate: it skips a symbol whose bars are the `MockDataEngine`
     flat $10.
   - Each symbol is isolated, so one failure does not stop the run.
5. Readers:
   - `pilots/observability.py` appends the predicate through `_scorable_expr`.
   - `pilots/forecast_skill.py` adds `matched_skill`.
   - `scripts/forecast_skill_report.py` adds the MATCHED table and
     `--models`.

## Tests
- `tests/test_forecast_tracker.py` covers:
  - sub-$1 origin rows are unscorable and excluded from the aggregates;
  - legacy, proxy and scored-row marking;
  - scoring from explicit bars, and a missing bar staying pending;
  - the matched subset;
  - readonly access to a ledger before migration.
- New `tests/test_score_pending_forecasts.py` covers:
  - a departed symbol is scored;
  - a missing bar stays pending;
  - the dry run writes nothing (the file stays byte-identical);
  - the synthetic gate;
  - sub-$1 marking;
  - error isolation and exit codes;
  - the loader makes no provider calls.
- `tests/test_forecasting_engine.py` covers the median row, checks that
  published values are unchanged, and that thin history gives no row.
  `tests/test_forecasting_improvements.py`: the spy now accepts `**kwargs`.
- `tests/test_pilots_forecast_skill.py` covers `matched_skill` and sub-$1
  exclusion.
- Run: targeted files only, with `-p no:xdist` (memory limit). The coordinator
  runs the full gate.

## Docs
- New `docs/known_issues/forecast_ledger_unscored_and_subpenny_2026_11.md`,
  plus a row in the index.
- `docs/architecture/signal-engines.md`: the forecasting entry.
- `docs/architecture/testing.md`: the new test file.
- Status line in `.claude/forecasting_rebuild_implementation_plan.md` (F1).
- Generated settings docs, regenerated because the new script changed the
  census file count.

## Not in scope
- Running `--write` against the live ledger. That is the coordinator's job,
  with the operator's OK.
- Fetching missing bars for departed symbols. That needs the network, so it
  is a separate step.
- Any skill-weight change.
- Webapp rendering of `matched_skill`.
