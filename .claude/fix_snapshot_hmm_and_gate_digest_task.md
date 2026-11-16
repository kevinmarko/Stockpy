# Fix snapshot HMM + gate digest — task tracker

Branch: `fix-snapshot-hmm-and-gate-digest`. Plan: `.claude/fix_snapshot_hmm_and_gate_digest_implementation_plan.md`.

## FIX 1 — state snapshot macro fields
- [x] Confirm `macro_raw` never carries `HMM_Risk_On_Probability` / `market_regime` / `SAHMREALTIME` (`data_engine.py::fetch_macro_raw_detailed`)
- [x] `_write_state_snapshot`: new `hmm_risk_on_probability` / `market_regime` / `sahm_rule` / `macro_fabricated_keys` kwargs
- [x] `vix` / `yield_curve` / `high_yield_oas` / `sahm_rule` → `_safe_float_or_none`; fabricated keys → null
- [x] Per-signal `hmm_risk_on` → `_safe_float_or_none` (was NaN token / fabricated 0.0)
- [x] `MacroEconomicDTO.sahm_used_fallback` (reporting-only) set by `MacroStep`
- [x] `StateSnapshotStep` threads the DTO values + `ctx.market.last_macro_raw_fabricated_keys`
- [x] Consumer check (observability, MCP, daily briefing, NotebookLM export, pilots/symbols, webapp types, data_api)
- [x] Tests in `tests/test_state_snapshot_parity.py` (3 new classes)

## FIX 2 — gate digest
- [x] `execution/gate_digest.py` (queue digest, reason parsers, summary, `--history`, fail-closed CLI)
- [x] `tests/test_gate_digest.py` (incl. reasons generated from the real `PreTradeRiskGate` checks)
- [x] Smoke run against the live queue and block log (read-only)

## Docs
- [x] `docs/architecture/execution.md` — `gate_digest.py` entry
- [x] `docs/architecture/orchestration-entrypoints.md` — snapshot macro-field sub-bullet
- [x] `docs/known_issues/state_snapshot_macro_fields_from_raw_dict.md` + README index row
- [ ] (integrator) `docs/architecture/testing.md` index entry for `tests/test_gate_digest.py` — listed in the walkthrough

## Verification
- [x] Targeted pytest (16 files) — green
- [x] `ruff check . --select=F821,F822,F823,E9` — clean
- [ ] Full `make local-ci` — integrator runs it
- [ ] Live snapshot check after merge + daemon restart (`hmm_risk_on_probability` non-null)

## Follow-up (honesty audit of PR #1167)
- [x] F1 macro kill-switch reason wording + digest `values_may_be_defaults` / data-unavailable form
- [x] F2 HTML report macro values via live DTO / None; template "unavailable"; no invented defaults
- [x] F3 per-signal numerics `_safe_float_or_none`; `_json_safe` + `allow_nan=False`
- [x] F4 deferred account checks in the text digest
- [x] F5 history counts before-window and future-dated rows
- [x] F6 `macro_data_unavailable` snapshot key
- [x] Real-gate wording tests for 8 checks
