# Walkthrough: macro inputs on pipeline paper decisions

## Why
The FRED oldest-observation fix (#1185/#1186) left two open items. (1) "callers still use
`fetch_macro_raw()`" was already done in code: the daemon reads `fetch_macro_raw_snapshot()`
through `read_macro_snapshot`, and the MCP server calls it directly. (2) the paper ledger never
recorded which macro inputs a kill-switch or regime decision used, so no decision could be replayed.

## What changed
- `execution/trade_context.py`: `macro_inputs_snapshot(macro_dto)` records the DTO's readings
  (yield curve, HY OAS, VIX, Sahm, inflation, nominal 10Y, HMM probability raw and calibrated),
  provenance (`data_unavailable`, `sahm_used_fallback`, per-key `macro_data_as_of`, HMM
  state/as-of/calibration flag, `dto_built_at`) and the DTO's own `kill_switch`/`market_regime`.
  Non-finite → `None`; raising properties → `None`; no DTO → `None`. Added as `macro_inputs` to
  the entry, signal-exit and ATR-stop JSON; dropped last under the budget. `CONTEXT_SCHEMA_VERSION` 2.
- `main_orchestrator.py`: exit and stop builders now get `macro_dto` (the same object the risk
  gate's macro kill-switch check reads).

## What did not change
Orders, sizes, `client_order_id`, the risk gate, kill switch and DB schema. Context building is still
wrapped by `_safe_decision_context` and fails open for the order. No flag: this is observability.

## Limits
Forward-only. Rows before the next daemon restart have no `macro_inputs`.
