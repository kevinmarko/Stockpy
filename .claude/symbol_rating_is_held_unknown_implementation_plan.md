# Symbol rating: unknown holding never recorded as "not held" (B5 / P6), implementation plan (2026-11-25)

Operator asked for B5 in-session and chose the storage design (AskUserQuestion, 2026-11-25): an **additive
`held_known` column**, not a nullable `is_held` (table rebuild) and not skipping the row.

## Problem
NaN `Robinhood Shares` (snapshot unknown) → `_record_symbol_ratings` stores `is_held=False` → `get_excluded_symbols`
(auto-drop, default on) reads the newest row's `is_held` → a possibly-held symbol on a BAD streak is drop-eligible.

## Changes
1. `rating/symbol_rating_store.py`
   - `held_known = deferred(Column(Boolean, nullable=True))` (deferred: un-migrated tables stay readable).
   - `_ensure_held_known_column` (write mode, idempotent `ADD COLUMN`, never raises) + `_table_has_held_known`.
   - `record_ratings`: `is_held=None` → `is_held=False, held_known=False`; else `held_known=True`.
   - `get_excluded_symbols`: newest row `held_known=False` → not excluded (fail open).
   - `get_recent` / `_row_to_dict`: `is_held: None` for unknown.
2. `pipeline/production_steps.py`
   - `_record_symbol_ratings`: NaN shares → `is_held=None`.
   - `_apply_symbol_rating_columns`: NaN shares → "No".
3. Tests: new `tests/test_symbol_rating_unknown_holding.py` (incl. old-schema migration); update the NaN test in
   `tests/test_production_steps_symbol_rating.py`.

## Docs
`docs/known_issues/symbol_rating_unknown_holding_recorded_not_held_2026_11.md` + README row; `docs/HOW_TO_GUIDE.md`
(auto-drop default was stale: says False, is True; add the unknown-holding rule); `docs/architecture/testing.md`;
findings P6 and backlog B5 marked done. CLAUDE.md: no rule changed.

4. (Added mid-session at the operator's request, same PR) `main_orchestrator.py` state-snapshot
   `symbol_rating_excluded`: `reporting/state_snapshot.py::_rating_is_excluded` takes `is_held=None` = unknown → False;
   the writer passes None for NaN shares. Regression test in `tests/test_state_snapshot_parity.py`.
5. (Found by the quick gate, unrelated) `webapp/src/screens/RuleTests.test.tsx`: two S3 re-base tests asserted
   detail-derived text synchronously after `findBy` and raced the detail re-render under load. Test-only `waitFor`
   fix in its own commit.

## Out of scope
No setting/default change; no order path.
