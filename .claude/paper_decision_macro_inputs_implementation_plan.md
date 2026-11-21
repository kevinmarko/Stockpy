# Record the macro inputs behind each paper decision

## Context

`docs/known_issues/fred_macro_snapshot_oldest_observation_2026_11.md` lists two open items.

1. **Callers still use `fetch_macro_raw()` and the `last_macro_raw_*` attributes.** This is
   already closed in code. `AsyncDataFetchStep` → `fetch_all_data_async(macro_report=...)` →
   `_fetch_macro_with_report` → `pipeline/advisory_inputs.py::read_macro_snapshot`, which calls
   `fetch_macro_raw_snapshot()` whenever the engine defines it. `investyo_mcp_server.py` calls
   the snapshot directly. The only `fetch_macro_raw()` left on these paths is the fallback for
   legacy test doubles, plus `macro_report=None` callers. The write-up is stale, so this is a
   docs fix only.
2. **Kill-switch and regime decisions can't be replayed.** The paper ledger never records the
   macro inputs each decision used. `_execute_broker_orders` already has the `macro_dto` that
   feeds `PreTradeRiskGate`'s macro kill-switch check (`main_orchestrator.py:954`). Only
   `build_entry_context` gets it, and even that keeps just the regime string. Exits (signal and
   ATR stop) get no macro context at all.

The fix is observability only, which the freeze allows. It is forward-only, never changes an
order, and changes no default.

## Change

### `execution/trade_context.py`
- New helper `macro_inputs_snapshot(macro_dto) -> Optional[dict]` (stdlib, never raises,
  `None` when no DTO is given). It reads from the DTO:
  - Values, with non-finite → `None` (never `0.0`): `yield_curve_10y2y` (`yield_curve`),
    `high_yield_oas` (`credit_spread`), `vix`, `sahm_rule_indicator`, `inflation`,
    `nominal_10y`, `hmm_risk_on_probability`, `hmm_raw_risk_on_probability`.
  - Provenance: `data_unavailable`, `sahm_used_fallback`, `macro_data_as_of` (per-key
    observation dates; `None` = placeholder), `hmm_regime_state`, `hmm_data_as_of`,
    `hmm_calibration_enabled`, `dto_built_at` (`date` as ISO).
  - Verdicts, each in its own try so one failure leaves `None`: `kill_switch` (`killSwitch`),
    `market_regime`.
  - `macro_inputs_status`: `"ok"` / `"partial"`.
- Add `"macro_inputs": macro_inputs_snapshot(macro_dto)` to:
  - the entry `key_indicators_json` (`build_entry_context` already takes `macro_dto`)
  - `build_exit_context` and `build_stop_exit_context`, through a new optional
    `macro_dto=None` kwarg (existing callers are unchanged).
- Within the JSON budgets, `macro_inputs` goes last in each `drop_order`, so it is kept
  unless the budget truly needs the room. It is about 600 bytes against budgets of
  8000 and 4000 bytes.
- `CONTEXT_SCHEMA_VERSION` 1 → 2, so readers can tell which rows carry `macro_inputs`.

### `main_orchestrator.py::_execute_broker_orders`
- Pass `macro_dto=macro_dto` to the `build_exit_context` and `build_stop_exit_context` calls
  (they already go through `_safe_decision_context`, which fails open).

### Untouched
Sizing, the risk gate, `client_order_id`, `OrderManager`, DB schema. The data goes into the
existing `key_indicators_json` / `exit_context_json` text columns.

## Tests: `tests/test_paper_trade_entry_exit_context.py`
- Entry, exit and stop contexts carry `macro_inputs` that match a real `MacroEconomicDTO`
  (values, `macro_data_as_of`, `kill_switch`, `market_regime`).
- A NaN Sahm or other non-finite value → `None`, and `data_unavailable=True` → `kill_switch`
  true (fails closed, as the DTO does).
- `macro_dto=None` → `macro_inputs` is `None`, and the rest of the context is unchanged.
- A DTO whose `killSwitch` raises → that field is `None`, the context is still built, and the
  order is not blocked.
- Budget: `macro_inputs` survives a context near the budget, after the earlier
  drop-order keys are removed.
- `_execute_broker_orders` passes `macro_dto` to the exit builders. Extend the existing
  wiring test in `tests/test_execute_broker_orders.py`.

## Docs
- `docs/known_issues/fred_macro_snapshot_oldest_observation_2026_11.md`: mark item 1 closed
  (with the call path above) and item 2 fixed forward-only. Decisions before the merge still
  can't be replayed.
- `docs/known_issues/README.md` row: update the "Still open" text.
- `docs/architecture/execution.md` (trade_context section): mention `macro_inputs` and
  schema v2.
- PR artifacts: `.claude/paper_decision_macro_inputs_{implementation_plan,task,walkthrough}.md`.

## Workflow and verification
- Branch `paper-decision-macro-inputs` from `origin/main`. PR, not a direct commit.
- `pytest tests/test_paper_trade_entry_exit_context.py tests/test_execute_broker_orders.py
  tests/test_paper_entry_rules.py tests/test_dto_models.py` shows zero failures.
- `make local-ci`, run alone (16 GB Mac), with the table in the PR. Merge once it is green.
- Live effect only after the next daemon restart. Nothing is backfilled.
