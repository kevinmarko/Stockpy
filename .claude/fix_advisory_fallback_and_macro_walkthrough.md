# Fix advisory fallback + macro — walkthrough

Area 2 of the 2026-11-23 analyst review: honesty of `engine/advisory.py::evaluate`, which feeds the
Robinhood execution queue, MCP `get_recommendation` / `trigger_forecasting`, the metrics API and
`engine/llm_commentary.py`. Full write-up:
`docs/known_issues/advisory_invented_macro_defaults_2026_11.md`.

## What changed

| Where | Change |
|---|---|
| `engine/advisory.py::_resolve_missing_macro_dto` / `_unavailable_macro_dto` (new) | Build a missing DTO via `pipeline.advisory_inputs.build_macro_dto(persist=False)`; on exception or a non-DTO, an all-NaN `data_unavailable=True` DTO (→ RECESSION, kill switch on). |
| `evaluate()` Step 7 | Uses the resolver instead of invented RISK-ON values; adds `"macro_unavailable"` (→ PARTIAL) when the resolved DTO is unmeasured. New keyword `macro_dto_is_fallback` keeps that disclosure when the caller ran the resolver. |
| `evaluate()` macro soft gate + `_build_rationale` [A] | Non-finite VIX/Sahm/curve read as "unavailable", never "nan". |
| `evaluate()` overlay | `is_bearish_forecast`/`is_bullish_forecast` require `forecast_is_fallback is not True`. |
| `evaluate()` verbose win rate, `_compute_kelly_sizing_detailed` | `cached_closed_trades(store)` instead of `store.closed_trades_df()`. |
| `pipeline/production_steps.py::AdvisoryOverlayStep._evaluate` | A missing `ctx.macro_dto` is resolved once per cycle and passed with `macro_dto_is_fallback=True`. |
| `conftest.py` + `pytest.ini` | Autouse `_stub_advisory_macro_resolver_in_tests` (benign measured DTO; no FRED in tests); opt out with `real_advisory_macro_resolver`. |

## Behaviour changes (no settings/defaults changed)

- Read-only callers (MCP, metrics API, llm_commentary) now get the real macro reading. Without FRED
  (no key, outage) they get RECESSION / no fresh BUY / PARTIAL instead of an invented RISK-ON BUY.
  They are slower (one FRED read + HMM fit per call).
- A forecast flagged fallback counts as flat in the holding overlay: no Case A full exit (SELL 0.80,
  exit 100 %), no bullish boost. Case C (gain + flat → HOLD instead of adding) can now fire on it — the
  conservative direction. Affects paper and the live queue's SELL sizing for held names in that case.
- Daemon: unchanged when `ctx.macro_dto` is set (the normal case).
- Live-queue BUY sizing: **unchanged** (open item 4 in the known-issues doc).

## Verification

- `tests/test_advisory_macro_and_fallback_fixes.py`: 21 tests; the 9 core regression tests fail on
  `origin/main`'s `engine/advisory.py` and pass on this branch.
- Targeted suites (advisory, MCP, metrics API, overlay step, llm_commentary, daemon queue): green.
- Reviews: `/code-review high` and an independent Fable subagent review; results in the PR.
- `make local-ci`: table in the PR.
