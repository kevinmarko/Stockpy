# Cross-sectional momentum vanished on Monday mornings (2026-12)

**Status:** fixed in code (2026-12-21, branch `bars-window-floor-xsec`). The live setting was restored the same day.

## Symptom
At 10:15 ET on 2026-12-21 the watch engine sent 63 alerts in about five seconds: 57 `action_change` and 6 `conviction_above`.
- ntfy refused two of them (HTTP 429).
- Every LLM rewording call failed (a separate issue: the Anthropic key was rejected).

38 of the 57 rating changes exactly reversed a change made by the Sunday 15:39 manual cycle. For example, AMGN went HOLD → SELL on Sunday and SELL → HOLD on Monday; CVX, DIS, FDX, MA and ATI did the same.

## Root cause
- **The requirement.** The 12-1m cross-sectional momentum rank (Jegadeesh-Titman) needs 252 + 22 + 1 = **275 closes**. Its three copies are `main_orchestrator.compute_xsec_momentum_ranks`, `pipeline/production_steps.py::_compute_xsec_momentum` and `pipeline/advisory_inputs.py::build_context_extras`.
- **The window.** The pipeline reads the trailing `BARS_BACKFILL_DAYS` CALENDAR days from the bar store (`HistoricalStore._read_from_db`: `date >= now - N days`). The live `.env` set **400**; the field default is 504.
- **Why it was intermittent.** A 400-day window holds 274-276 NYSE sessions, depending on where weekends and holidays fall at its start and on whether today's bar exists yet. DIS, counted from the store at each cycle time:

| Cycle | Sessions in the window | xsec ranks that cycle |
|---|---|---|
| Thu 12-17 / Fri 12-18 | 275 | 245 of 257 |
| Sun 12-20 15:39 | 274 | 2 of 257 (RS and NSC store one extra bar) |
| Mon 12-21 04:27 to 09:14 | 274 (no bar for today yet) | 2 of 257 |
| Mon 12-21 10:14 | 275 (today's in-progress bar after the open) | 247 of 258 |

- **How often.** A scan of every archived cycle snapshot since 2026-12-01 (`OUTPUT_DIR/history/state_snapshot_*.json`) found the same collapse on **Mon 12-07, Mon 12-14 and Mon 12-21** before the open. On no other day was the rank missing for more than 11-14 symbols, which genuinely lack history.
- **The effect.** Without the momentum input, a symbol's composite score moved by up to 13 points (DIS 36 → 30, PANW 52 → 65). Ratings near a threshold flipped, and flipped back once the input returned.
- **Why it went unnoticed.** The only trace was an INFO line: "Context pre-compute (pipeline shared_context): 2 xsec ranks".

## Impact (Monday mornings, before the open)
- Watch alerts at the collapse, then again at the recovery.
- Pre-market paper trading (04:00-09:30) and the execution queue were written from ratings scored without momentum.
- The module sleeves pick once per ET session from the first cycle. The cross-sectional momentum sleeve's Monday pick was therefore made with no momentum scores at all, three Mondays running.
  - This is a measurement artifact in that experiment, recorded here; nothing was rewritten.

## Fix
1. **Live, 2026-12-21:** `BARS_BACKFILL_DAYS` = 504 was written to the runtime flags store (`runtime_flags_writer.write_override`, actor recorded). The store outranks `.env`, and the daemon re-reads it each wake.
   - The operator should also set `.env` to 504, or remove the line, so the two agree.
   - Restoring 504 also returns the HMM regime's SPY fitting window to its default 504 days.
2. **Code:** `data/bars_window.py::serving_lookback_days()` serves `max(450, BARS_BACKFILL_DAYS)` calendar days, which is 307-312 sessions.
   - 450 was already the advisory path's floor (`_MIN_BARS_LOOKBACK_DAYS`, scoring-parity reason G). The pipeline now uses it too, so the pipeline and advisory windows are equal by construction.
   - Used by `DataEngine.fetch_technical_raw_cached` and its fallback, `advisory_bars_lookback_days`, `_cycle_bars_for_advisory`, `ForecastTracker`'s cycle-bars reuse, `validation/pit_hmm_regime.py` (it mirrors production's served window), `api/data_api.py`'s symbol backfill, the MCP bar refresh tools and `scripts/scoring_parity_diff.py`.
   - `BARS_BACKFILL_DAYS` keeps its other meaning, the number of BARS a cold-start or re-backfill asks the provider for. FMP cost is unchanged; the floor only lengthens a database read.
3. **Loud when it happens again:** `_warn_if_xsec_coverage_collapsed` logs a WARNING when fewer than half of 20 or more priced symbols get a rank. It names the 275-close requirement, the median symbol's bar count and the window.

## Not changed / still open
- The weekday ~10:20 alert bursts on other days (20-43 changes on 12-16 to 12-18, with full momentum coverage) are new prices at the open, a milder and legitimate effect.
- Alert bursts now go out as one digest push (`WATCH_ALERT_DIGEST_THRESHOLD`, default 5, branch `watch-alert-digest`, 2026-12-21), which ends the ntfy 429s and the per-alert LLM calls whatever causes a burst.
- The rejected Anthropic key is the operator's to replace in `.env`.

Tests: `tests/test_bars_window.py`; `tests/test_production_steps_coverage_wave2.py` updated for the floored window.
