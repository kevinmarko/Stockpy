# Round-trip follow-up (#1481 review): implementation plan

Branch `round-trip-followup`. Follow-up to #1481 (fe4e64b9), which made one position round trip one
trade (partial closes tagged at write, merged at read by `(strategy, symbol, side, entry_ts)` via
`execution/model_trade_policy.py::merge_round_trips` / `group_round_trips_df`). A review found
readers that still disagree.

## 1. Exclusion per round trip (SHOULD-FIX)
Problem: `EXCLUDED_TRADES` was applied per row before the merge. The paper ledger matches
`(trade_id, symbol, entry_ts)`, the transactions ledger `(symbol, entry_ts)`. Excluding only a
partial close (id 1, P&L 80) left the final close (id 2, P&L 120) counted as "the round trip" in the
freeze count and probe gate (CONSTRAINT #4), while Kelly dropped both.

Fix: a group rule in one place. `filter_model_trades` widens an exclusion to every row of the same
round trip (`_spread_to_round_trips`). The freeze script's `pipeline_owned` / `counted_close_rows`
use the same rule on dicts (`_excluded_round_trip_rows`, `_merged_round_trip_keys`), and the
excluded list's reason names the round trip. "Round trip" means exactly what `merge_round_trips`
merges: more than one row, at least one tagged partial. Untagged legacy rows that share a key stay
separate trades and are excluded one by one, so no already-closed trade is regrouped and the live
count is unchanged. `main_orchestrator._model_paper_closed_count` selects `side` / `partial_close`
(when those columns exist) so the frame it filters carries the key.

## 2. Kelly pace == Kelly sample (SHOULD-FIX)
`sizing/kelly_pace.py::collect_kelly_pace`: `group_round_trips_df(filter_model_trades(...))`, the
same sample `sizing/kelly.py` counts. This fixes the "36 of 30 … sample full" display while Kelly
was off (`feature_freeze_status.py` text line, `pilots/paper_outcomes.py` `kelly_pace`).

## 3. Edge Ratio scoring (SHOULD-FIX)
`pipeline/advisory_inputs.py::build_scoring_edge_ratio_map`: `group_round_trips_df` after
`filter_model_trades`, so a capped exit spread over k cycles is one trade toward the minimum (10) and
the lookback (20). The merged row keeps the last close's `exit_ts`, so no lookahead is added.
This affects live queue ranking only when bridged paper partial closes exist. The live DB had 0 on
2026-11-25.

## 4. partial_close migration failure (NIT)
- `data/paper_account_store.py`: the `paper_closed_trades` column migration now logs at WARNING.
- `_record_closed_trade` sets `partial_close` only when the column exists
  (`_has_partial_close_column(session)`: cached per store and probed on the session's own
  connection, because a second connection from a StaticPool engine rolls back the open fill
  transaction).
- The column is `server_default=FetchedValue()` (no DDL change), and the mapper is
  `eager_defaults=False`, so an INSERT that leaves it unset omits it instead of sending NULL or
  RETURNING it.

## 5. Stuck-exit entry cleared on any full fill (NIT)
`execution/fmp_paper_broker.py`: any full fill clears `stale_quote_rejects` for `(symbol, side)`.
Before, only an exit-budgeted fill cleared it, so a capped exit later filled with ADV unknown
(`cap_budget=None`) stayed listed as stuck.

## 6. Docs (NIT)
`docs/architecture/execution.md`: the entry and exit budgets are separate, so the combined
per-window participation can reach ~2× the cap by design. The clear-on-full-fill wording is updated
to match item 5.

Left alone (reviewed as fine): `ml/training_data.py`, display-only readers, main_orchestrator daily
P&L per row.

## Tests
`tests/test_round_trip_followup.py` (new): the three readers agree on an exclusion; excluding the
final close drops the partial; pace == Kelly count for 12×3 closes; Edge Ratio sees one trade per
round trip; a forced ALTER failure leaves closes working (untagged); a full fill with ADV unknown
clears a capped exit.

Defaults changed: none.
