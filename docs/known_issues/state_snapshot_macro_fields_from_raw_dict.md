# `state_snapshot.json` hid the HMM probability (macro fields read from the raw FRED dict)

**Status:** Fixed on branch `fix-snapshot-hmm-and-gate-digest` (2026-11-16); takes effect on the
next daemon restart after merge. Observability only — risk-gate verdicts, sizing and the execution
queue are unchanged (one risk-gate *reason string* changed wording; see the follow-up below).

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

### Follow-up commit (honesty-audit findings on PR #1167)

- **Per-signal `kelly_target` / `price` / `advisory_conviction` / `advisory_position_pct`** used
  `float(x or 0.0)` too (NaN → bare `NaN` token, missing → fabricated `0.0`); they are now
  `_safe_float_or_none`. The whole snapshot additionally passes through
  `main_orchestrator._json_safe` (non-finite float → `null`) and is dumped with
  `allow_nan=False`, for the live file and its `history/` copy, so no NaN can reach either (e.g.
  `shares`, which keeps its `0.0`-for-not-held semantics but could carry a NaN).
- **New top-level key `macro_data_unavailable`** (`MacroEconomicDTO.data_unavailable`; `null`
  without a DTO): `true` means `market_regime` (`RECESSION`) and `macro_kill_switch` are the
  DTO's fail-closed verdicts on missing/substituted inputs, not measured ones.
- **HTML report** (`StateSnapshotStep` → `diagnostics_and_visuals.generate_html_report`): it read
  `T10Y2Y`/`BAMLH0A0HYM2` with `0.5`/`3.5` defaults, `SAHMREALTIME` (never present) with a `0.3`
  default and `DGS10 - CPIAUCSL_YoY` (never present) as `4.0 - 2.0`, and fell back to a `"NEUTRAL"`
  regime. It now uses the snapshot's sourcing (`main_orchestrator._macro_raw_reading`, the DTO's
  Sahm only when real, real yield `None`, regime label from the DTO or `"UNKNOWN"`); the template
  renders `None` as "unavailable", and `generate_html_report`'s own invented defaults
  (-0.25 / 6.0 / 0.6 / 2.5) are now `None`.
- **Risk-gate wording (verdict unchanged):** `macro_kill_switch_check` reported the DTO's VIX/Sahm
  even when the kill switch fired because `data_unavailable` was true, i.e. it showed MacroStep's
  placeholders (VIX 15.0, Sahm 0.0) as readings. It now says `macro kill switch active (macro data
  unavailable, failing closed; regime=...)` in that case, and appends `; inputs measured` only
  when the DTO affirmatively reports `data_unavailable=False`.

Consumers checked for `null` in the newly nullable per-signal fields: `pilots/symbols.py`,
`pilots/scoring.py`, `pilots/radar_ranking.py`, `pilots/forecasts.py`, `pilots/calibration.py`
(all coerce via `_coerce_float`/`cf`/`_finite_or_none`/`_positive_or_none`), `api/data_api.py`
(`_coerce_float`), `scripts/snapshot_diff.py` (`_effective_conviction` → `None`),
`scripts/daily_briefing.py` and `shared/report_viewer_helpers.py` (`float(x or 0)`, unchanged
output), `scripts/export_notebooklm.py` (`_fmt_kelly_pct` → "N/A"); webapp types for these come
from the API layer, which already types them `number | null`.

Tests: `tests/test_state_snapshot_parity.py::TestMacroFieldsFromLiveDto`,
`::TestStateSnapshotStepThreadsLiveDto`, `::TestMacroStepDisclosesSahmFallback`,
`::TestHtmlReportRendersUnavailableMacro`, `::TestJsonSafe`; `tests/test_gate_digest.py::
TestParsersTrackRiskGateWording` (real `PreTradeRiskGate`, including `data_unavailable=True`).

## Not changed / follow-ups

- `api/data_api.py::get_macro_sentiment` still coerces a `null` `vix`/`sahm_rule`/
  `high_yield_oas`/`yield_curve` to `0.0` before scoring (`float(x or 0.0)`). That is the same
  number it received before this fix, so its output does not change, but it is a CONSTRAINT #4
  gap of its own: when a reading is unavailable the endpoint scores a fabricated 0.0.
- With the regime now real, `pilots/scoring.py` resolves the regime-specific signal weights
  (`REGIME_SIGNAL_WEIGHTS`) for its read-side ranking instead of the default weights it fell back
  to under `"UNKNOWN"` — matching what `strategy_engine.py` actually used. `scripts/snapshot_diff.py`
  will report one `UNKNOWN → <regime>` regime change on the first snapshot after the restart.
- Diagnosing which gate blocks the queue no longer needs the snapshot:
  `python -m execution.gate_digest` (same branch) parses the queue's `gate_reasons`.
