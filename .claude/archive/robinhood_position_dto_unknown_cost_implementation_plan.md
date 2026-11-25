# Plan: an unknown average cost or dividend total stops becoming `0.0` in the holdings columns and advice

## Context
#1202 made `PortfolioPosition.average_cost` and `dividends_received` `Optional` (`None` = unknown) in the Robinhood account snapshot. One hop downstream, the unknown is turned back into a real-looking zero:

- `data/robinhood_portfolio.py::account_snapshot_to_robinhood_positions` passes `None` into `RobinhoodPositionDTO` (`dto_models.py:810`).
- Its constructor runs `self._to_float(x)` with the default `0.0`, so `average_cost=None` → **0.0** and `total_dividends=None` → **0.0**.
- Consequences (CONSTRAINT #4):
  1. `StrategyEngine.evaluate_security` writes `"Robinhood Avg Cost": 0.0` (and Dividends 0.0). This flows into `dashboard_df` and from there to the HTML report.
  2. `RobinhoodPositionDTO.true_break_even` becomes `max(0, 0 - divs/shares) = 0`. `_generate_robinhood_advice` then takes its `true_break_even > 0 else 0.0` branch and prints **"Up 0.00%"**, a fabricated return.
  3. A NaN dividend total also gives break-even `0.0`, because `max(0.0, nan)` is `0.0`. `tests/test_dto_boundary_contracts.py` pins this as a known quirk, "not fixed here".
  4. The HTML report (`diagnostics_and_visuals.py:1020-1041`) reads an unknown avg cost as `0.0`. It computes unrealized P&L as `(price − 0) × shares`, the whole market value counted as profit, and a P&L % of 0.0.

**Not in this path (checked):** none of these values feed sizing, orders or the risk gate.
- `RobinhoodPositionDTO` is read only for the four display columns and the advice string (`strategy_engine.py:631-634, 638-651`).
- `is_held` (`production_steps.py:1676`) reads `Robinhood Shares`, which is unchanged: quantity is always a real float after #1202.
- The earlier follow-up "`queue_builder._build_risk_context` maps an unknown average cost to `avg_entry_price=0.0`" is **harmless, closed with no change**:
  - `PreTradeRiskGate` never reads `avg_entry_price`.
  - The queue skips `portfolio_heat` and the other account-level checks (`QUEUE_DEFERRED_CHECKS = ACCOUNT_LEVEL_CHECKS`, owned by the Agentic preflight), so the queue's `unrealized_pl` 0.0 is never used either.

Outcome: an unknown cost basis or dividend total reaches the dashboard as NaN, which is null in JSON and "—" in the report. The advice says the cost basis is unknown instead of inventing a return. Known values behave exactly as today.

## Changes

### 1. `dto_models.py::RobinhoodPositionDTO`
- `average_cost` and `total_dividends` become `Optional[float]`: `self._to_float(x, None)`. The existing helper already supports a `None` default, and `tests/test_no_fabricated_metrics.py:289` pins that. A non-finite value (NaN or inf) is also stored as `None`, so there is one "unknown" spelling. `shares` stays `float`.
- The default for the `total_dividends` keyword stays `0.0`. A caller that omits it means "no dividends", which is today's contract. Only an explicit `None` means unknown.
- `true_break_even -> Optional[float]`:
  - `average_cost is None` gives `None`.
  - `shares <= 0` gives `average_cost` (unchanged).
  - Unknown dividends mean no dividend adjustment, which is `average_cost` itself. This matches `engine/advisory.py`'s existing "None = no dividend adjustment".
  - Otherwise the result is `max(0.0, cost − divs/shares)`, as today.
- `__repr__` handles `None` without raising.

### 2. `strategy_engine.py`
- Columns: `"Robinhood Avg Cost"` and `"Robinhood Dividends"` emit `float("nan")` when the DTO field is `None`. They keep `0.0` when there is no position (unchanged, a measured empty).
- `pipeline/production_steps.py:3207-3209` already does `float(...)`, so it passes NaN through; `float(None)` would have raised there, which is why NaN is used and not `None`.
- `_generate_robinhood_advice`: when `true_break_even is None`, the signal advice is kept but the return is not stated. Examples: "Accumulate more. Cost basis unknown, so the return can't be measured." and "Maintain existing 7.0 shares. Return unknown (no cost basis)." The `shares <= 0` branch and the known-cost wording are unchanged.

### 3. `diagnostics_and_visuals.py` (HTML report holdings table)
- `AvgCost` and `Dividends` read with `default=None`. An unknown value stays `None`; the existing NaN→None sanitizer already handles NaN.
- `UnrealizedPL` is derived only when `AvgCost is not None`, otherwise `None`. `UnrealizedPLPct` is `None` when there is no cost basis, not `0.0`.
- Template cells: the P&L and P&L % cells add an `is not none` guard and show "—". The Dividends detail shows "—" for `None` instead of `$0.00`. The AvgCost cell already shows "—" for a falsy value, and the `None` case is now explicit.

### Out of scope (reported)
- `data/robinhood_client.py::fetch_positions` (`float(... or 0.0)`): it has no production caller, only its own tests. I'm leaving it and noting it.
- `r.get_dividends() or []`, where a swallowed failure reads as $0 dividends: unchanged, already recorded in the known-issue doc.

## Tests (each new one fails on today's code)
- `tests/test_dto_boundary_contracts.py`:
  - `average_cost=None` gives `None`, and break-even `None`;
  - `total_dividends=None` gives `None`, and break-even equals `average_cost`;
  - NaN dividends give `None`, and break-even equals `average_cost`. This **replaces** the pinned `max(0.0, nan)` quirk test, which is now fixed, with its docstring updated;
  - an omitted dividends argument stays `0.0`;
  - `repr` with `None` does not raise.
- `tests/test_strategy_engine.py::TestGenerateRobinhoodAdvice`: an unknown cost gives advice with no "%" and with "unknown", for each signal branch, and never "0.00%".
- `tests/test_strategy_eval_display_honesty.py`:
  - a held position with `average_cost=None` gives a NaN `Robinhood Avg Cost` column and a real `Robinhood Shares`;
  - `Action Signal`, `Kelly Target` and the other decision columns are identical to the known-cost case.
- `tests/test_html_report.py`: an unknown avg cost renders "—" for avg cost, P&L and P&L %, never `+$<market value>`.
- `tests/test_robinhood_portfolio.py`: the adapter passes `None` through end to end (snapshot to DTO).
- Regression proof: revert with `git apply -R` and show the new tests failing.

## Documentation
- `docs/architecture/data-layer.md` (DTO contract) and `docs/architecture/signal-engines.md` (`strategy_engine` Robinhood columns/advice).
- `docs/known_issues/robinhood_snapshot_fabricated_zero_on_swallowed_api_failure.md`: mark the DTO follow-up fixed, and record the `queue_builder` follow-up as checked and harmless, with the reason.
- `docs/architecture/testing.md`, for the new tests.
- `.claude/robinhood_position_dto_unknown_cost_{implementation_plan,task,walkthrough}.md`.
- Regenerate `docs/settings_liveness.json` and `docs/settings_field_census.*` if line shifts in edited files require it; check them before the full gate.

## Verification
1. Targeted: `pytest tests/test_dto_boundary_contracts.py tests/test_strategy_engine.py tests/test_strategy_eval_display_honesty.py tests/test_html_report.py tests/test_robinhood_portfolio.py tests/test_state_snapshot_parity.py`.
2. Settings artifacts: `pytest tests/test_settings_liveness.py tests/test_measure_settings_census.py`.
3. `make local-ci ARGS="--profile pr"`, with the table in the PR. There is no webapp change: the `/data` and `state_snapshot` shapes already carry null for these columns.
4. Draft PR from `callingallships/modest-bell-m2yzcc`, subscribe, squash-merge after green, then sync.
