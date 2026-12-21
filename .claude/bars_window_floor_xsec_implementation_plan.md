# Bars window floor for cross-sectional momentum: implementation plan

Operator request (2026-12-21), after the root-cause trace of the 10:15 63-alert burst: "Restore 504 and guard".

## Root cause (traced in session)
The live `BARS_BACKFILL_DAYS` was 400 calendar days, and the 12-1m xsec rank needs 275 closes. A 400-day
window holds 274-276 sessions. It held 274 on Sun/Mon before the open (12-07, 12-14, 12-21), so the rank
vanished for nearly every symbol, ratings flipped, and they flipped back after the open. Full write-up:
`docs/known_issues/xsec_momentum_short_bar_window_2026_12.md`.

## Steps
1. **Live (no code):** write `BARS_BACKFILL_DAYS=504` to the runtime flags store via
   `runtime_flags_writer.write_override` (operator OK; audited). The operator aligns `.env`.
2. **`data/bars_window.py`:** `serving_lookback_days()` = `max(450, BARS_BACKFILL_DAYS)`, plus the
   `XSEC_REQUIRED_BARS` and `MIN_SERVING_LOOKBACK_DAYS` constants. Stdlib + settings only.
3. **Use it wherever the setting meant "the window served":**
   - `data_engine.fetch_technical_raw_cached` and its fallback
   - `advisory_bars_lookback_days` (same 450 floor, now shared)
   - `_cycle_bars_for_advisory`'s window check
   - `ForecastTracker` cycle-bars reuse
   - `validation/pit_hmm_regime.PitHmmConfig.from_settings`
   - `api/data_api.py` symbol backfill
   - the MCP bar-refresh tools
   - `scripts/scoring_parity_diff.py`
4. **Leave alone:** the BARS count for cold-start and re-backfill (`HistoricalStore._get_bars_db_path`).
   FMP cost is unchanged.
5. **Warning:** `_warn_if_xsec_coverage_collapsed` in `StrategyEvalStep` fires when fewer than half of the
   priced symbols are ranked (20 or more symbols).

## Tests
- `tests/test_bars_window.py`: the floor; pipeline == advisory window; data_engine asks for 450 at 400;
  the PIT window; the 274/275 edge; the warning (collapse, full coverage, small universe, never raises);
  the module stays dependency-light.
- `tests/test_production_steps_coverage_wave2.py`: two assertions updated for the floored window.

## Docs
- `docs/known_issues/xsec_momentum_short_bar_window_2026_12.md` and its README row
- `docs/architecture/data-layer.md` (served bar window)
- the `settings.py` field description

## Defaults changed
None. The field default stays 504, and the new 450 floor only acts below it.
Behaviour change: a configured window under 450 days now serves 450.
