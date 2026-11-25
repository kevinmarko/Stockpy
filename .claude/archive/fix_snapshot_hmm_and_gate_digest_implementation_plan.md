# Fix: snapshot hides the HMM probability + gate digest tool — implementation plan

Branch: `fix-snapshot-hmm-and-gate-digest`. Approved by the operator (bug fix + observability,
allowed under the step 7 feature freeze). No trading behavior changes: the risk gate, sizing and
queue builder are untouched; FIX 1 only changes what `state_snapshot.json` reports, FIX 2 is a
new read-only CLI.

## FIX 1 — `state_snapshot.json` macro fields

### Findings (verified against code)

`main_orchestrator._write_state_snapshot(macro_raw, ...)` reads several macro fields from
`macro_raw`, the raw pre-DTO fetch dict. `DataEngine.fetch_macro_raw()` only ever returns
`T10Y2Y`, `BAMLH0A0HYM2`, `UNRATE`, `VIXCLS` (`data_engine.py::_MACRO_HARDCODED_FALLBACK` and the
FRED branch). So:

| Snapshot key | Read from | Live result | Same bug? |
|---|---|---|---|
| `hmm_risk_on_probability` | `macro_raw["HMM_Risk_On_Probability"]` | always `None` | yes — real value is `MacroEconomicDTO.hmm_risk_on_probability` |
| `market_regime` | `macro_raw["market_regime"]` | always `"UNKNOWN"` | yes — real value is `MacroEconomicDTO.market_regime` |
| `sahm_rule` | `macro_raw["SAHMREALTIME"]` | always `0.0` (fabricated) | yes — real value is `MacroEconomicDTO.sahm_rule_indicator` (from `MacroEngine._calculate_sahm_rule_detailed`) |
| `vix` / `yield_curve` / `high_yield_oas` | `VIXCLS` / `T10Y2Y` / `BAMLH0A0HYM2` | real when FRED served it; `0.0` when the key is missing; the hardcoded fallback literal (15.0 / 0.5 / 3.5) when FRED failed | key present, but `float(x or 0.0)` fabricates 0.0 and fabricated fallback values pass as real |
| per-signal `hmm_risk_on` | `row["HMM_Risk_On_Probability"]` via `float(x or 0.0)` | NaN row → literal `NaN` token in the JSON (invalid JSON for a browser `JSON.parse`); missing column → fabricated `0.0` | reachable: `processing_engine.py` writes NaN when the HMM did not run |

### Change

1. `_write_state_snapshot` gains keyword-only-in-practice args (all default `None`, so every
   existing caller and test is unchanged):
   - `hmm_risk_on_probability` — the DTO value; falls back to the (never-populated) `macro_raw`
     key so the default path is byte-identical to today.
   - `market_regime` — the DTO label; falls back to `macro_raw["market_regime"]`, then `"UNKNOWN"`
     (kept as the explicit unknown label: `pilots/scoring.py`, `scripts/snapshot_diff.py`,
     `api/data_api.py` and the webapp all read it as a string).
   - `sahm_rule` — the DTO value; falls back to `macro_raw["SAHMREALTIME"]`.
   - `macro_fabricated_keys` — `DataEngine.last_macro_raw_fabricated_keys`; any of
     `VIXCLS`/`T10Y2Y`/`BAMLH0A0HYM2` in it is written as `null`.
   - `vix`/`yield_curve`/`sahm_rule`/`high_yield_oas`/`hmm_risk_on_probability` all go through
     `numeric_utils.safe_float` (`_safe_float_or_none`): missing / NaN / inf → `null`, a genuine
     `0.0` stays `0.0`.
   - per-signal `hmm_risk_on` → `_safe_float_or_none` (null instead of `NaN`/`0.0`).
2. `pipeline/production_steps.py`:
   - `MacroStep` records `ctx.context_extras["macro_sahm_used_fallback"] = bool(sahm_used_fallback)`
     (no behavior change; the DTO already folds it into `data_unavailable`).
   - `StateSnapshotStep` passes `hmm_risk_on_probability`, `market_regime`, `sahm_rule` (only when
     the step recorded `macro_sahm_used_fallback is False`; otherwise `None`) and
     `macro_fabricated_keys` from `ctx.market`.

### Consumer check (all handle `null` already)

`pilots/observability.py` (`_finite_or_none`), `investyo_mcp_server.py` (`_num`),
`scripts/daily_briefing.py` (None-guarded), `scripts/export_notebooklm.py` (None → "N/A"),
`pilots/symbols.py` (`cf`), webapp `types.ts` (`number | null`) + `Observability.tsx` /
`MacroRegimeBanner.tsx` (`fmtNum`/`== null`), `api/data_api.py::get_macro_sentiment`
(`float(x or 0.0)` — unchanged behavior: it still coerces null to 0.0 there, exactly as it
received 0.0 before; noted as a follow-up, not changed here). No top-level key is added or
removed, so `tests/test_state_snapshot_parity.py`'s schema pin is unaffected.

### Tests

`tests/test_state_snapshot_parity.py` — new `TestMacroFieldsFromLiveDto` class:
- DTO probability (incl. a genuine `0.0`) round-trips; `None` → `null`.
- `market_regime` kwarg wins over `macro_raw`; absent → `macro_raw` → `"UNKNOWN"`.
- `sahm_rule` kwarg; absent and no `SAHMREALTIME` → `null` (was `0.0`).
- missing / fabricated `VIXCLS` etc. → `null`; real values pass through.
- per-signal `hmm_risk_on`: NaN → `null`, real → value; file parses with a strict
  (`parse_constant` raising) JSON loader.
- `StateSnapshotStep` threads the DTO + fabricated keys + sahm-fallback flag (writer patched).

## FIX 2 — `execution/gate_digest.py`

Read-only CLI: `python -m execution.gate_digest [--json] [--queue PATH] [--output-dir DIR]
[--history [--days N]]`.

- Queue path: `--queue`, else `settings.OUTPUT_DIR/execution_queue.json` (same resolution as
  `execution/agentic_preflight.py` / `agentic_research.py`).
- Per intent: symbol, side, action, target_notional, qty, `gate_allowed`, `allow_place`, and each
  `gate_reasons` entry parsed into `check`, `observed`, `threshold`, `comparator`, `unit`,
  `fields` (named extras such as `regime`, `vix`), `parsed` (bool), `raw`. Parsers are explicit
  per-check regexes matching `execution/risk_gate.py`'s reason strings; anything that does not
  match keeps `observed`/`threshold` `None` and `parsed=False` — never guessed.
- Summary: intents blocked per check, gate-passed-but-not-placeable count (e.g. `mode=review`),
  malformed-intent count, and the note that `run_all` stops at the first failing check.
- `--history`: streams `OUTPUT_DIR/risk_gate_blocks.jsonl` line by line, last N days (default 7),
  block counts per check per ET day; corrupt lines / bad timestamps are counted, not dropped
  silently. Note in output: the log holds every gate caller's blocks, not only queue intents.
- Fail closed: missing / unreadable / corrupt / wrong-shape queue (or block log) →
  `{"status": "unavailable", "reason": ...}` and exit code 2. Never raises to the shell.
- Tests: `tests/test_gate_digest.py`.

## Documentation step

- `docs/architecture/execution.md` — new `gate_digest.py` entry.
- `docs/architecture/orchestration-entrypoints.md` — `_write_state_snapshot` macro-field sourcing.
- `docs/known_issues/state_snapshot_macro_fields_from_raw_dict.md` — new write-up, plus an index
  line in `docs/known_issues/README.md`.
- Not touched (owned elsewhere this round): `CLAUDE.md`, `AGENTS.md`,
  `docs/architecture/testing.md` — the index entries they would need are listed in the
  walkthrough for the integrator.

## Verification

`/Users/kevinlee/Stockpy-live/.venv/bin/python -m pytest tests/test_state_snapshot_parity.py
tests/test_main_orchestrator.py tests/test_gate_digest.py <production_steps + synthetic gate +
daemon primary tests> -q` and `ruff check . --select=F821,F822,F823,E9`. Not the full `make ci`
(shared machine; the integrator runs it).
