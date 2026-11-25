# Fix advisory fallback forecast + invented macro defaults — implementation plan

Branch: `fix-advisory-fallback-and-macro` (from `origin/main` 9c3b0796c). Area 2 of the 2026-11-23
analyst review. Bug-fix tier under the feature freeze; touches `engine/advisory.py` (engine tier → PR).

## Verified findings (read in code before changing)

1. `engine/advisory.py` Step 7: `macro_dto is None` → hand-built RISK-ON DTO (VIX 18, Sahm 0, OAS 3.5,
   curve 0.50, `data_unavailable=False`), nothing added to `partial_flags`. Callers that pass None:
   MCP `get_recommendation` and `trigger_forecasting`, `api/metrics_api.py::get_symbol_signals`,
   `engine/llm_commentary.py`. A BUY can be shown in a real recession with `data_quality=OK`.
2. Holding overlay: `is_bearish_forecast` / `is_bullish_forecast` ignore `forecast_is_fallback`, so
   Case A (full exit at conviction 0.80) and the bullish boost act on a forecast the scoring
   already treats as uninformative.
3. `closed_trades_df()` called directly in the verbose-rationale block and in
   `_compute_kelly_sizing_detailed` → one full-table read per symbol, even inside
   `sizing_cycle_cache()`.
4. (Document only) live-queue BUY sizing ignores the HMM regime multiplier, meta-label composite
   and cold-start scale-in.

## Changes

1. New helper `_resolve_missing_macro_dto()` in `engine/advisory.py`: calls
   `pipeline.advisory_inputs.build_macro_dto(persist=False)` (read-only: no macro_history upsert,
   no refit of the warm HMM). If it raises or returns a non-DTO → `MacroEconomicDTO` with all-NaN
   readings and `data_unavailable=True` (forces `market_regime=RECESSION`, hard gate). When the
   resolved DTO is `data_unavailable`, add `"macro_unavailable"` to `partial_flags`. A
   caller-supplied DTO is used as-is (daemon behaviour unchanged).
   - Daemon guard: `AdvisoryOverlayStep` resolves a missing `ctx.macro_dto` once per cycle
     instead of letting every symbol rebuild it (per-symbol-work rule).
   - Soft-gate rationale skips non-finite VIX/Sahm (no "VIX=nan").
2. `is_bearish_forecast`/`is_bullish_forecast` require `forecast_is_fallback is not True`.
   A fallback forecast is now "flat": Case A and the bullish boost cannot fire; Case C (gain +
   flat forecast → HOLD instead of adding) can — the conservative direction.
3. Both reads go through `sizing.kelly.cached_closed_trades(store)`.
4. No code change; open item with proposed fix in the known-issues doc.

## Tests (`tests/test_advisory_macro_and_fallback_fixes.py`)
- `evaluate(macro_dto=None)` with the builder raising → action not BUY, `macro_unavailable` flag,
  `data_quality == "PARTIAL"`.
- builder returns `data_unavailable=True` → flag set; builder returns a healthy DTO → no flag.
- caller-supplied DTO → builder never called.
- held at −12 %, precomputed forecast = price × 0.965, fallback=True → no `case_a_exit`,
  `suggested_exit_pct != 1.0`; same with fallback=False → Case A fires.
- 3 BUY symbols inside `sizing_cycle_cache()` with a counting store → 1 read.

## Docs
- New `docs/known_issues/advisory_invented_macro_defaults_2026_11.md` (+ README row), including the
  open live-sizing item (finding 4).
- `docs/architecture/orchestration-entrypoints.md` advisory notes.
- `api/metrics_api.py` docstring (no longer "neutral defaults").
- `.claude/fix_advisory_fallback_and_macro_task.md`, `..._walkthrough.md`.

## Defaults / behaviour changes
No settings change. Behaviour: read-only callers now see real macro (or a fail-closed
RECESSION/PARTIAL result) instead of invented RISK-ON; a fallback forecast no longer drives Case A
or the bullish boost (paper + live queue SELL sizing on held names is affected in that case).
