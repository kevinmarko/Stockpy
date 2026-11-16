# `state_snapshot.json` hid the HMM probability (macro fields read from the raw FRED dict)

**Status:** Fixed on branch `fix-snapshot-hmm-and-gate-digest` (2026-11-16); takes effect on the
next daemon restart after merge. Observability only — the risk gate, sizing and the execution
queue were never affected and are unchanged.

## Symptom

Since at least 2026-11-02 every `OUTPUT_DIR/state_snapshot.json` showed
`"hmm_risk_on_probability": null` and `"market_regime": "UNKNOWN"`, and `"sahm_rule": 0.0`.
Meanwhile `execution/risk_gate.py::hmm_regime_check` was blocking every queued BUY with
`hmm_regime: HMM risk-off=1.000 > block threshold 0.80` — the HMM had run and returned a
risk-on probability of exactly `0.0`. Anyone reading the snapshot (the webapp Observability tab
and macro banner, the MCP regime widget, `scripts/daily_briefing.py`, the NotebookLM export)
saw "HMM did not run" while the gate was acting on "fully risk-off".

## Root cause

`main_orchestrator._write_state_snapshot(macro_raw, ...)` read these fields from `macro_raw`,
the raw pre-DTO fetch dict:

```python
"market_regime": str(macro_raw.get("market_regime", "UNKNOWN")),
"sahm_rule": float(macro_raw.get("SAHMREALTIME", 0.0) or 0.0),
"hmm_risk_on_probability": _safe_float_or_none(macro_raw.get("HMM_Risk_On_Probability")),
```

`DataEngine.fetch_macro_raw()` only ever returns `T10Y2Y`, `BAMLH0A0HYM2`, `UNRATE` and
`VIXCLS`. The HMM probability, the regime label and the Sahm reading exist only on the
`MacroEconomicDTO` that `pipeline/production_steps.py::MacroStep` builds — the object the risk
gate reads. So the three keys always resolved to their defaults. `hmm_regime_state` and
`macro_kill_switch` had already been fixed the same way (threaded from the DTO by
`StateSnapshotStep`); these three were missed.

Related CONSTRAINT #4 issues in the same block:

- `vix` / `yield_curve` / `high_yield_oas` used `float(x or 0.0)`: a missing key became a
  fabricated `0.0`, and when FRED failed, `DataEngine`'s hardcoded fallback (`VIXCLS=15.0`,
  `T10Y2Y=0.5`, `BAMLH0A0HYM2=3.5`) was published as if it were a reading, although the engine
  records those keys in `last_macro_raw_fabricated_keys`.
- Per-signal `hmm_risk_on` used `float(row.get("HMM_Risk_On_Probability", 0.0) or 0.0)`.
  `processing_engine.py` writes `NaN` when the HMM did not run; `NaN` is truthy, so the snapshot
  got a bare `NaN` token (not valid JSON for a browser `JSON.parse`), and a missing column gave a
  fabricated `0.0`. Consumer: `pilots/symbols.py` → webapp Symbol Detail "Risk-on/Risk-off" badge.

## Fix

- `_write_state_snapshot` takes `hmm_risk_on_probability`, `market_regime`, `sahm_rule` and
  `macro_fabricated_keys` (all default `None`; the old `macro_raw` keys remain the fallback so
  existing callers and tests are unchanged). Every macro number goes through
  `numeric_utils.safe_float`: missing / NaN / inf → `null`, a genuine `0.0` stays `0.0`.
  Fabricated `VIXCLS`/`T10Y2Y`/`BAMLH0A0HYM2` are `null`. `market_regime` keeps `"UNKNOWN"` as
  its explicit unknown label (consumers read it as a string).
- `MacroEconomicDTO` gained a reporting-only `sahm_used_fallback: Optional[bool]` (default
  `None`), set by `MacroStep` from `MacroEngine._calculate_sahm_rule_detailed()`. Not read by
  `killSwitch`/`market_regime` (`data_unavailable` already carries it for the safety logic).
- `StateSnapshotStep` passes the DTO's three values (Sahm only when `sahm_used_fallback is
  False`) and `ctx.market.last_macro_raw_fabricated_keys`.
- Per-signal `hmm_risk_on` uses `_safe_float_or_none`.

No snapshot key was added or removed, so the schema pin in `tests/test_state_snapshot_parity.py`
is unchanged; consumers already accept `null` for every changed field (`pilots/observability.py`,
`investyo_mcp_server.py`, `scripts/daily_briefing.py`, `scripts/export_notebooklm.py`,
`pilots/symbols.py`, webapp `types.ts`).

Tests: `tests/test_state_snapshot_parity.py::TestMacroFieldsFromLiveDto`,
`::TestStateSnapshotStepThreadsLiveDto`, `::TestMacroStepDisclosesSahmFallback`.

## Not changed / follow-ups

- `api/data_api.py::get_macro_sentiment` still coerces a `null` `vix`/`sahm_rule`/
  `high_yield_oas`/`yield_curve` to `0.0` before scoring (`float(x or 0.0)`). That is the same
  number it received before this fix, so its output does not change, but it is a CONSTRAINT #4
  gap of its own: when a reading is unavailable the endpoint scores a fabricated 0.0.
- With the regime now real, `pilots/scoring.py` resolves the regime-specific signal weights
  (`REGIME_SIGNAL_WEIGHTS`) for its read-side ranking instead of the default weights it fell back
  to under `"UNKNOWN"` — matching what `strategy_engine.py` actually used. `scripts/snapshot_diff.py`
  will report one `UNKNOWN → <regime>` regime change on the first snapshot after the restart.
- Per-signal `kelly_target`, `price` and `shares` still use `float(x or 0.0)`; out of scope here.
- Diagnosing which gate blocks the queue no longer needs the snapshot:
  `python -m execution.gate_digest` (same branch) parses the queue's `gate_reasons`.
