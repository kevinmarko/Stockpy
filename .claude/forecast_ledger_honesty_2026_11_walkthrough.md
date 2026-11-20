# Forecast-ledger honesty (2026-11): walkthrough

Branch `forecast-ledger-honesty`. Plan:
`.claude/forecast_ledger_honesty_2026_11_implementation_plan.md`. Issue
write-up: `docs/known_issues/forecast_ledger_unscored_and_subpenny_2026_11.md`.

## What changed, file by file

- **`forecasting/forecast_tracker.py`**
  - New constants and columns:
    - `MIN_SCORABLE_ORIGIN_PRICE = 1.0`, `UNSCORABLE_ORIGIN_BELOW_MIN` and
      `MODEL_MONTE_CARLO_MEDIAN`. The new model is in `ALL_MODEL_NAMES`,
      `NON_BLEND_MODEL_NAMES` and `_SKILL_ARITHMETIC_EXCLUDED`.
    - Columns `origin_price REAL` and `unscorable_reason TEXT`, in the DDL
      and in `_migrate_add_bound_columns`.
  - New helpers:
    - `ledger_columns` and `scorable_rows_sql` (the SQL predicate, `""` on an
      unmigrated ledger).
    - `closes_from_bars`, `_naive_origin_maps`, `_resolve_origin` and
      `_restrict_to_common_days`.
    - Memoized `_et_day_of_ts_str` / `_due_of_ts_str`. Same results as before,
      but a 10^6-row backlog has only ~10^4 distinct timestamps.
  - `record_forecasts(..., origin_price=None)` writes the origin on every row,
    defaulting to the naive price, and marks sub-$1 rows in both the upsert
    and the insert.
  - `update_actuals(symbol, horizons, actual_price, as_of, *, bars=None)`:
    - now = `plan_actuals` (read-only) + one write transaction;
    - marks sub-$1-origin pending rows and scores the rest;
    - writes back the same-cycle naive origin;
    - `actual_price` may be `None` (no fallback);
    - given `bars=`, it never makes a live fetch.
  - `_load_closes` / `_resolve_due_date_prices(closes=...)`: same due-date and
    holiday rule as before.
  - `plan_unscorable_scored` + `mark_unscorable` handle rows scored before
    the rule. Error becomes NULL, `actual_price` is kept, nothing is deleted,
    and it is idempotent.
  - `scorable_rows_sql` is appended to these readers: `get_skill_weights`,
    `get_error_by_model`, `pending_count`, `completed_count`,
    `get_forecast_reliability_curve`, `coverage_report`,
    `interval_score_stats`, `skill_vs_naive`, `naive_gate_stats` and
    `gate_side_by_side`.
  - New `matched_skill_vs_naive`.
- **`forecasting_engine.py`**
  - `run_monte_carlo(..., return_median=False)`. With `True` it returns a
    4-tuple: the median of the same simulation, NaN on failure paths. The
    default triple is unchanged.
  - The horizon loop asks for the median, unpacks by index (so 3-tuple test
    fakes still work), and records `monte_carlo_median` only when the
    `monte_carlo` row is recorded.
  - The published values are unchanged. A test proves this byte for byte
    against a triple-only run.
- **`data/historical_store.py`**: `read_stored_bars` wraps `_read_from_db`.
  It is DB-only and returns an empty frame on error.
- **`scripts/score_pending_forecasts.py`** (new)
  - Runs over every ledger symbol, with its stored bars.
  - Uses `plan_actuals` + `plan_unscorable_scored` for the dry run, and
    `update_actuals` + `mark_unscorable` for `--write`.
  - Skips a symbol whose bars are the `MockDataEngine` $10 (synthetic gate).
  - Each symbol runs in its own try/except. The report has counts by model
    and the source of each origin price.
  - Exits 2 when the ledger cannot be read.
- **`pilots/observability.py`**: `_scorable_expr(conn)` is appended in the
  portfolio stats, by-symbol stats, decay and coverage bulk queries.
- **`pilots/forecast_skill.py`**: adds a `matched_skill` block (best model
  first; it degrades to `reason: "error"` on its own).
- **`scripts/forecast_skill_report.py`**: per horizon, the "OWN days" table is
  now followed by the MATCHED table, with `--models`.
- **Tests**
  - `tests/test_forecast_tracker.py`: the schema sets and the 8-model count;
    new classes `TestMinScorableOriginPrice`, `TestScoreFromExplicitBars`
    and `TestMatchedSkillVsNaive`.
  - New `tests/test_score_pending_forecasts.py`.
  - `tests/test_forecasting_engine.py`: `TestMonteCarloMedianLedgerRow`.
  - `tests/test_pilots_forecast_skill.py`: `TestMatchedSkill`.
  - `tests/test_forecasting_improvements.py`: the spy accepts `**kwargs`.
- **Docs**
  - The known-issue file and its index row.
  - `docs/architecture/signal-engines.md` and `docs/architecture/testing.md`.
  - Status line in `.claude/forecasting_rebuild_implementation_plan.md`.
  - Regenerated `docs/settings_field_census.{json,md}` and
    `docs/settings_liveness.json`. The new script changes the scanned file
    count; no setting changed.

## Behavior notes
- **Only sub-$1 symbols change in the live pipeline.**
  - Their rows stop being scored and drop out of `get_skill_weights`, so
    they cold-start.
  - The F3 gate stats were already sub-$1-free (`compute_skill_vs_naive`'s
    `min_price`), so gate decisions do not move.
  - Rows with an unknown origin keep today's treatment.
- **`pending_count` and the observability "pending" now exclude unscorable
  rows.** They will never be scored, so counting them as pending was wrong.
- **The engine edit touches `run_monte_carlo`'s signature.** The task asked
  to stay inside the ledger-write region. The median has to come from the
  same simulation as the published mean, so the change is an additive
  keyword argument on `run_monte_carlo` plus the one call site in the
  horizon loop. The rest is in the ledger-write region.
- **The webapp does not render `matched_skill`.** The field is additive in
  the JSON. `webapp/src/api` types and the mock are untouched, since no
  screen reads the field. A screen would be new UI and needs the operator's
  OK under the freeze.

## Verification (this branch, targeted, `-p no:xdist`)
- 886 passed across 22 targeted files, including:

  | file | passed |
  |---|---|
  | `test_forecast_tracker.py` | 145 |
  | `test_score_pending_forecasts.py` | 16 |
  | `test_forecasting_engine.py` | 81 |
  | `test_forecasting_lookahead.py` | 33 |
  | `test_pilots_forecast_skill.py` | 14 |
  | `test_forecast_skill_uplift.py` | 6 |

  The other files were f1/f2/f3, the ledger cleanup and backfill tests,
  observability, pilots_forecasts, the synthetic-gate inner writers,
  historical_store, the settings census, the call-timeouts AST guard, the
  db-path guard, env loading and the synthetic-leftovers audit.
- Not run here: `make ci` / `make local-ci` (the memory limit; the
  coordinator runs the full gate).

## Live dry run (read-only, 2026-11-20)
See the known-issue doc for the table. The short version:
- 17,750 rows would be scored from stored bars.
- 30,688 pending and 12,356 already-scored rows would be marked unscorable,
  across 33 sub-$1 symbols.
- 782,884 past-due rows have no stored due-date bar and stay pending (almost
  all from departed symbols).
- 567,723 rows are not yet due.
