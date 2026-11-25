# Walkthrough: an unknown average cost or dividend total stops becoming 0.0

## The bug
#1202 kept an unknown Robinhood average cost / dividend total as `None` in the
account snapshot. `account_snapshot_to_robinhood_positions` then built a
`RobinhoodPositionDTO`, whose constructor called `_to_float(x)` with its
default `0.0`. The unknown became a real-looking zero one hop downstream:
"$0.00 avg cost" in the dashboard, a break-even of 0, advice that said
"Up 0.00%", and an HTML report whose unrealized P&L was the whole market value.

## What changed
- `dto_models.py`: `average_cost`/`total_dividends` are `Optional[float]`
  (`_finite_or_none`: `None` for `None`, NaN/inf or unparseable). Omitting
  `total_dividends` still means `0.0`. `true_break_even` is `None` for an
  unknown cost and unadjusted for unknown dividends. This also fixes the
  `max(0.0, nan) == 0.0` quirk the boundary tests had pinned.
- `strategy_engine.py`: the two columns are NaN (JSON `null`) when unknown;
  NaN rather than `None` because `pipeline/production_steps.py` calls
  `float(...)` on them. The advice keeps the signal and says the return is
  unknown.
- `diagnostics_and_visuals.py`: P&L / P&L % are derived only from a known cost
  basis and a real price (> 0), else "—"; an unknown dividend total is "—".
  The AvgCost cell keeps its falsy check so a non-held row's measured 0.0
  still shows "—" rather than "$0.00".

## What did not change, and why
- Decisions: the DTO feeds only display columns and the advice string;
  `is_held` reads `Robinhood Shares` (a real float). Pinned by
  `test_held_position_with_unknown_cost_is_nan_not_zero` (decision columns
  identical to the known-cost case).
- `execution/queue_builder._build_risk_context`'s 0.0 average cost / P&L:
  `PreTradeRiskGate` never reads `avg_entry_price`, and the queue defers
  `portfolio_heat` and the other account-level checks to the Agentic
  preflight, so those zeros never reach a decision.
- `data/robinhood_client.py::fetch_positions`: no production caller.

## Verification
- Targeted suites pass; with the source fix reverted, 17 of the new tests fail.
- Settings liveness / census artifacts unchanged (no settings reads moved).
- `make local-ci ARGS="--profile pr"`: see the PR.
