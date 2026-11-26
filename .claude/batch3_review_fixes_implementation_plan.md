# batch3-review-fixes — implementation plan

Post-merge review of #1461 (volume-aware paper fills). Paper only; no
real-money / Robinhood / queue / credential change. No new setting, no default
changed.

## 1. Exit budget in `FMPPaperBroker._volume_plan` (SHOULD-FIX)
* Classify the order with the existing `_reduces_existing_position(intent)`
  (same `(symbol, strategy_id)` lookup `apply_fill` books against; a lookup
  failure = "not reducing", i.e. the old, stricter entry budget).
* Window: extended hours count only fills inside that session's window
  (`shared.market_hours.paper_session_window`); regular hours keep the ET day.
  An unknown window fails closed to the ET day (more fills counted, never fewer).
* Entries: `pct x ADV - all fills in the symbol in the window` (unchanged rule,
  window-scoped).
* Reducing orders: `pct x ADV - today's REDUCING fills in the symbol in the
  window`, read from `paper_closed_trades.qty` (every reducing fill writes one
  closed-trade row for exactly the reduced qty) via a new
  `PaperAccountStore.reduced_qty_between`. Entries never consume the exit budget.
  Same fraction (`PAPER_FILL_MAX_ADV_PARTICIPATION` / `PAPER_EXT_MAX_ADV_PARTICIPATION`).
* Telemetry: a cap-rejected or partially-capped reducing order is recorded in
  `execution/stale_quote_rejects.py` with a new `kind="participation_cap"`, so
  `paper_stuck_exits` lists it; a later full fill of a reducing order clears it.
  `session_rejects` / `stuck_exits` rows gain a `kind` key (default `stale_quote`).

## 2. One round trip = one trade (SHOULD-FIX)
Approach: **group at the readers**, never rewrite the ledgers. A partial
reduction keeps writing its own `paper_closed_trades` row and bridged `trades`
row (audit trail intact); the freeze count and the Kelly sample merge rows of
the same position `(strategy, symbol, side, entry_ts)` into one trade:
qty summed, entry/exit prices qty-weighted, realized P&L summed, exit_ts = last.
A single-row (full) close maps to itself, unchanged. Rows with no entry_ts
(legacy) are never merged. Grouping runs AFTER the main_pipeline/model-strategy
filter and the `EXCLUDED_TRADES` exclusion, and the key includes the strategy,
so sleeves can never merge into a pipeline trade.
* `execution/model_trade_policy.py::merge_round_trips` (list of dicts) and
  `group_round_trips_df` (DataFrame).
* `sizing/kelly.py::aggregate_kelly_lower_bound` groups `model_all` and `sample`.
* `scripts/feature_freeze_status.py::pipeline_owned` groups the counted trades;
  `summarize` also reports `closed_pipeline_rows` (raw) next to the count.

## 3/4. `execution/paper_liquidity.py` (NITs)
* Cold-lookup key lock acquired with a bounded wait (`_LOCK_WAIT_SECONDS`, 10 s);
  on timeout the caller gets "unknown (lookup in progress)" uncached.
* Empty/None daily bars = a failed fetch (retried after 600 s), not a day-long
  "no data" answer. Too-few-sessions stays a cached source answer.

## 5. Webapp (NIT)
`PaperBrokerOrder.status` gains `"partially_filled"`; a mock partial-fill row;
Paper Broker orders table shows ordered vs filled qty for it. Browser check in
mock mode.

## Docs
`docs/architecture/` paper-fill doc section for the cap budgets (find owner doc);
freeze-script docstring; module docstrings. No CLAUDE.md rule change.

## Verification
Targeted tests (every existing test importing fmp_paper_broker, paper_liquidity,
paper_account_store, feature_freeze_status, kelly, model_trade_policy) +
`make local-ci ARGS="--profile quick"`.
