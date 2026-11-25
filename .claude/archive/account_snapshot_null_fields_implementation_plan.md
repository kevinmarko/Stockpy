# Plan: stop the Robinhood account snapshot from turning missing values into `0.0`

## Context
In #1196 I recorded a follow-up: `HistoricalStore.latest_account_snapshot()` (`data/historical_store.py:1384`) turns NULL columns into `0.0`.

- **Account fields:** `buying_power or 0.0`, `total_equity or 0.0`, `total_dividends or 0.0`.
- **Position fields:** `qty or 0.0`, `avg_cost or 0.0`.

A missing equity therefore reads as "$0 equity". This is a CONSTRAINT #4 violation (a fabricated number that looks real).

Exploring the code showed the reader is only half the problem.

- **The only production writer is `save_account_snapshot`.** It stores whatever the live fetch built, so NULLs reach the DB only through hand-written or legacy rows.
- **The live fetch makes the same fake zeros at the source** (`data/robinhood_portfolio.py` ~453–474):
  - `equity … or "0"` and `buying_power … or "0"`;
  - `float(data.get("quantity") or 0.0)` and `average_buy_price or 0.0`.
  - The empty-response case already raises: `docs/known_issues/robinhood_snapshot_fabricated_zero_on_swallowed_api_failure.md`. What is left is a non-empty response with the field missing or unparseable.
- **`AccountSnapshot.buying_power/total_equity/total_dividends` are typed `float`.** The reader cannot return an honest `None` until the type allows it.

Outcome: an unknown value stays unknown (`None`) from fetch to DB to every reader. Every reader shows "unavailable"/"—" or fails closed, and none crashes.

## Recommended approach

### 1. Account fields become `Optional[float]` (the core fix)
`data/robinhood_portfolio.py`:
- Make `AccountSnapshot.buying_power`, `total_equity` and `total_dividends` `Optional[float]`. The docstring will say that `None` means unknown, never zero.
- In `from_dict`, read them with the existing `_opt_float()` (same file). The JSON cache can then round-trip `null`.
- In the live fetch, keep today's fallback chains exactly (`equity` → `extended_hours_equity`; `buying_power` → `cash`, first present non-empty string wins). Parse with `_opt_float`. When no field parses, the value is `None` with a WARNING, not `"0"`. A real `"0.0000"` from Robinhood stays `0.0`.
- Make the `logger.info("…equity=%.2f…")` line safe for `None`, so it no longer prints a logging traceback.
- Leave `total_dividends` from the dividends loop as is. It is a real sum, so `0.0` means no dividends. See Out of scope for the swallowed-failure case.

`data/historical_store.py::latest_account_snapshot`: pass NULL through as `None`, with no `or 0.0`.

Readers that would crash on `None`, each fixed to show "unavailable" or `null`:
- `investyo_mcp_server.py:2518-2520`: the markdown summary f-strings (`:,.2f`) show "unavailable".
- `broker_live_execution_mcp.py:314-315, 338-339`: `float(snapshot.total_equity)` becomes the file's existing `_opt()` pattern, which emits `null`.
- `diagnostics_and_visuals.py:515-532`: the Jinja `"{:,.0f}".format(...)` tiles show "—" when `None`. There is no production caller today; this is a cheap guard for the new type.

Readers that are already safe. These are checked, not changed:
- `execution/queue_builder.py` (`_f()` turns `None` into `0.0`, and a BUY with notional ≤ 0 makes no intent). Unknown equity therefore gives no buy order, the same fail-closed behavior as today.
- `engine/portfolio_context.py:226` and `engine/portfolio_exposure.py:143` (`or 0.0`, unchanged behavior).
- `pilots/simulation.py`, `pilots/observability.py` (`_finite_or_none`).
- `api/pilots_api.py` equity curve (skips `None` points).
- `api/data_api.py` (`/data/account` webapp type is already `number | null`).
- `execution/agentic_preflight.py` (reads the Agentic MCP account, not this class).

Webapp: in `webapp/src/api/types.ts`, the `Portfolio` interface (`total_equity`, `buying_power`, `total_dividends`) becomes `number | null`, matching what `pilots/portfolio.py` passes through. The screens already render with null-safe `fmtUsd` (Dashboard.tsx:188/205, Portfolio.tsx:229/250). The typecheck will flag any arithmetic on these fields. Add a mock fixture case or unit test for a `null` equity.

### 2. Position `average_cost` becomes `Optional[float]`
Today a missing average cost displays as "$0.00 avg cost" in `/portfolio`, `/data/account`, the MCP table and the chat tool. That is the same fabricated value.
- `PortfolioPosition.average_cost` becomes `Optional[float]`. `from_dict` uses `_opt_float`. The live fetch uses `_opt_float(data.get("average_buy_price"))`, and the reader passes NULL through.
- The cost-basis math in the reader and in `position_values()` treats `None` like the existing "no basis" (≤ 0) case, so P&L is `None`. That is today's result, without the fake 0.
- Readers:
  - `engine/advisory.py:1217` already catches the `TypeError` and uses NaN, giving "no usable cost basis". No change.
  - `queue_builder` `_f()`: no change.
  - `account_snapshot_to_robinhood_positions` feeds `RobinhoodPositionDTO._to_float(None)`, which already gives 0.0. That keeps today's dashboard-column behavior; the DTO stand-in is pre-existing, see Out of scope.
  - Fix the `investyo_mcp_server.py:2530` `f"${pos.average_cost:.2f}"` format.
  - Webapp `PortfolioPositionView.avg_cost` becomes `number | null` (Portfolio.tsx:436 already uses `fmtUsd`).
  - `PaperBroker.tsx:315` reads the paper broker, a different type. No change.

### 3. Position `quantity` stays `float`; a row with no quantity is skipped and logged
`quantity` is read as `> 0` in `engine/advisory.py:1190/1208` and multiplied in many places, so `None` there would break the cycle.
- A share count that is unknown cannot be valued, sized or held honestly. Both the live fetch and the reader skip such a position with a WARNING naming the symbol, instead of showing "0 shares". The live fetch already does this for any per-symbol parse error (the try/except at ~471).
- A real `0` from Robinhood is kept as-is.

### Out of scope (reported, not changed)
- **`r.get_dividends() or []`.** A swallowed dividends failure reads as $0 dividends, and robin_stocks gives no way to tell that apart from "no dividends".
- **`RobinhoodPositionDTO._to_float` defaults `None` to 0.0.** That is DTO-wide behavior, a separate sweep.
- **The `equity`/`extended_hours_equity` "0" string precedence.** Unchanged.
- **`pipeline/production_steps.py::_empty_account_snapshot`.** A deliberate empty account for an unavailable snapshot; unchanged.

## Files
- `data/robinhood_portfolio.py`: types, `from_dict`, live fetch, log line.
- `data/historical_store.py`: reader.
- `investyo_mcp_server.py`, `broker_live_execution_mcp.py`, `diagnostics_and_visuals.py`: `None`-safe rendering.
- `webapp/src/api/types.ts`, plus `mock.ts` or a test fixture for a null-equity case.
- Tests: extend `tests/test_historical_store_unpriced_positions.py` (or a new `tests/test_account_snapshot_null_fields.py`), plus `tests/test_robinhood_portfolio.py`, the MCP tests, and `tests/test_broker_live_execution_mcp.py`.

## Tests (each fails on today's code)
- Reader:
  - a DB row with NULL `buying_power`, `total_equity` and `total_dividends` returns `None` for each;
  - NULL `avg_cost` returns `average_cost=None` and P&L `None`;
  - NULL `qty` skips the row and logs a warning;
  - real `0.0` values stay `0.0`.
- Round trip: save, then load, keeps `None`. `to_dict` → `from_dict` keeps `None`.
- Live fetch (mocked robin_stocks):
  - a profile without `equity` or `extended_hours_equity` gives `total_equity=None`, not 0;
  - a holding without `quantity` is skipped;
  - a holding without `average_buy_price` gets `average_cost=None`.
- Readers:
  - the MCP account summary and `broker_live_execution_mcp` render `None` as "unavailable" / `null` without raising;
  - `queue_builder` with `total_equity=None` emits no BUY intent (fail closed).
- Webapp: typecheck, plus a unit test showing "—" for null equity.

## Documentation
- `docs/architecture/data-layer.md`: `AccountSnapshot` / `PortfolioPosition` field contract (`None` = unknown).
- `docs/known_issues/robinhood_snapshot_fabricated_zero_on_swallowed_api_failure.md`: add the residual missing-field path and the reader fix, with status.
- `.claude/account_snapshot_null_fields_{implementation_plan,task,walkthrough}.md` (task-scoped names, CLAUDE.md rule 6).

## Verification
1. The targeted pytest files above.
2. `npm run --prefix webapp typecheck` and vitest.
3. A browser check in mock mode with a null-equity fixture on Portfolio and Dashboard: shows "—", 0 console errors.
4. `make local-ci ARGS="--profile pr"`, with the table pasted into the PR.
5. Draft PR from `callingallships/modest-bell-m2yzcc`. Subscribe to it, then squash-merge after verification and sync main.
