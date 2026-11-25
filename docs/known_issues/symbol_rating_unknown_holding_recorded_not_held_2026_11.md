# Symbol ratings recorded an unknown Robinhood holding as "not held" (2026-11)

**Status:** Fixed (2026-11-25). Found by the T4 `pipeline/` bug sweep
(`.claude/bug_sweep_pipeline_2026_11_findings.md`, finding P6; backlog item B5). Severity 4 (LOW), CONSTRAINT #4.
Reachable on any cycle where the Robinhood account snapshot fails, with `SYMBOL_RATING_ENABLED` and
`SYMBOL_RATING_AUTO_DROP_ENABLED` both on (the defaults). No setting changed. The operator chose the storage
design (an additive flag column) on 2026-11-25.

## Symptom

When the account snapshot is unknown, `StrategyEvalStep` writes NaN to `Robinhood Shares` for every symbol. A
measured "not held" is `0.0`, so NaN means exactly "unknown".

`pipeline/production_steps.py::_record_symbol_ratings` computed `float(row.get("Robinhood Shares", 0.0) or 0.0) > 0`.
NaN is truthy, so this became `NaN > 0`, which is `False`. The rating row was stored with `is_held=False`, a measured
"not held" that nobody measured.

`rating/symbol_rating_store.py::get_excluded_symbols` decides auto-drop from the **newest** row's `is_held`. A symbol
on a BAD streak (5 cycles by default) whose newest row came from an outage cycle became drop-eligible even if it was
held.

The drop-time callers (`data/portfolio_sync.py::compute_tracked_universe` and `resolve_universe`) subtract the live
held set, so a held symbol was actually dropped only when the live held set was **also** unknown at that moment. When
both failed, the pipeline stopped scoring a position the operator owns, including its RISK REDUCE exits.

The diagnostic column `Symbol_Rating_Excluded` (`_apply_symbol_rating_columns`) had the same flaw in memory: NaN
shares became `fillna(0)`, so it could show "Yes" for a symbol whose holding was unknown.

## Fix

`is_held` is `NOT NULL` in the live table, and SQLite cannot drop that constraint without rebuilding the table. The
operator chose an additive column, following the repo's existing migration pattern
(`forecasting/forecast_tracker.py::_migrate_add_bound_columns`):

- **Schema.** `symbol_rating_events.held_known BOOLEAN NULL`:
  - `True`: the holding was measured.
  - `False`: the holding was unknown. `is_held` is stored as `False` only because the column is NOT NULL, and it
    is not a fact.
  - `NULL`: a row written before the column existed. It reads as measured, its old meaning.
- **Migration.** A write-mode `SymbolRatingStore` adds the column on open with `ALTER TABLE … ADD COLUMN`.
  - It checks the live schema first, so it is idempotent.
  - It never raises: on failure the store keeps working on the old columns and logs a warning.
  - The column is mapped `deferred`, so a read-only store opened before any write-mode store (the universe build
    at daemon start) does not name a missing column. Until the migration runs, every row reads as measured.
- **Writer.** `_record_symbol_ratings` sends `is_held=None` for NaN shares. `record_ratings` stores that as
  `is_held=False, held_known=False`.
- **Auto-drop.** `get_excluded_symbols` never excludes a symbol whose newest row has `held_known=False`. "Don't
  know" means keep tracking, the store's existing fail-open rule. The outage cycle's tier is real data, so it still
  counts toward the BAD streak. Once a later cycle measures "not held", the drop proceeds as before.
- **API.** `get_recent` reports `is_held: None` for an unknown holding. It has no production consumer today.
- **Diagnostic column.** `Symbol_Rating_Excluded` shows "No" when shares are NaN, consistent with auto-drop.

## Regression test

`tests/test_symbol_rating_unknown_holding.py`. Run against the origin/main store and pipeline:

- NaN shares were recorded as `is_held=False` (`assert False is None`). Now they are unknown; `0.0` stays
  `False` and `10.0` stays `True`.
- A symbol whose newest row is unknown was excluded (`'AAA' not in {'AAA', 'BBB'}`). Now it is kept, and a
  measured not-held symbol on the same streak is still dropped.
- No `held_known` column was added to an old-schema table. Now it is added, the migration is idempotent, legacy
  rows read as measured, and a read-only store on the un-migrated table keeps working.
- The outage cycle still counts toward the BAD streak. This guard passes before and after.

`tests/test_production_steps_symbol_rating.py::test_nan_robinhood_shares_is_unknown_holding_never_excluded`
(previously `test_nan_robinhood_shares_treated_as_not_held`) used to pin "Yes" for NaN shares. That test was written
to keep a vectorizing refactor bit-identical, not to endorse the semantics. It now expects "No".

## State snapshot (fixed in the same PR)

`main_orchestrator.py` built the state snapshot's `symbol_rating_excluded` with
`_rating_is_excluded(sym, is_held=shares > 0)`, so NaN shares also read as "not held" and the field could report
`true`. `reporting/state_snapshot.py::_rating_is_excluded` now accepts `is_held=None` (unknown), which returns
`False`, and the writer passes `None` for NaN shares. `holdings` was already correct: `NaN > 0` is False, so an
unknown holding is not listed as held, which would be a fabrication in the other direction.

Regression test: `tests/test_state_snapshot_parity.py::TestRatingExcludedUnknownHolding` drives the real writer
(`main_orchestrator._write_state_snapshot`) against a seeded rating DB. Before the fix it fails with
`assert True is False`; after, the unknown symbol reports `false` and a measured not-held symbol with the same
streak still reports `true`.
