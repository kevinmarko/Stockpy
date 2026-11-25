# Walkthrough — review follow-ups: queue snapshot, dry-run lock, regime data freshness, honest zeros (2026-11-17)

Follow-up to #1179 (`.claude/review_fixes_maths_pipeline_2026_11_17_walkthrough.md`). The
operator approved fixing the four items #1179 left open, choosing the queue-snapshot design
for the race; three smaller honesty items from the same review were added. Three agents
worked on disjoint file sets; the parent updated the `robinhood-execution` skill (both
copies), the `AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED` description, the safety-framework doc,
and regenerated the settings census/liveness docs.

## 1. Queue snapshot (agentic cycle race)
- `execution/agentic_cycle.py`: `begin` reads the live queue once (`read_live_queue`), gates
  on those bytes, and `start_cycle` snapshots them atomically to
  `OUTPUT_DIR/agentic/<run_id>/execution_queue.json` (read back + sha256-checked; recorded
  as `cycle.json.queue_snapshot`). A failed snapshot fails the start (one push, then
  `already_handled`).
- Every stage reads `$QUEUE` (the snapshot): coordinator prompt, preflight `--queue`,
  `agentic_research validate --queue`, Scout/Analyst/Risk/Trader agent prompts, and the
  `robinhood-execution` skill's unattended section.
- New `verify-queue <run_id>`: the Trader's identity check before placing (refuses a
  missing/modified/foreign/dry-run snapshot, or a newer live queue that says kill switch /
  mode off). A newer live queue alone is not a failure — it waits for the next cycle.
- `launch` follows the run actually started if the queue changed between gate and begin.
- Tests: `tests/test_agentic_cycle_queue_snapshot.py` (31).

## 2. Dry-run ↔ real-cycle exclusion
- `execution/agentic_dryrun.py`: `<sandbox>/active.json` marker with heartbeat; live while the
  heartbeat is < 30 min old and the run < 90 min old (time-based: every step is a short CLI
  process, so a pid means nothing). New `guard <id>` (heartbeat + re-check for a running
  cycle) and `end <id>` subcommands; the `/rh-agentic-dryrun` command calls `guard` around the
  live-input steps and `end` on every exit.
- The real cycle gate skips with `dryrun_active` (a skip, not a failure alert); `begin`
  re-checks after writing `cycle.json` and backs out if a dry run appeared.
- Tests: `tests/test_agentic_dryrun_active_marker.py` (27).

## 3. Regime reading labelled with its data date; explainer read-only
- `MacroEconomicDTO.hmm_data_as_of` (US/Eastern date of the last SPY bar fed to the HMM),
  set by `build_macro_dto`.
- `build_macro_dto(persist=False)` (used by the explainer and so the preflight's live read):
  read-only HistoricalStore, no `macro_history` upsert, HMM fitted on a copy (the warm
  detector is not refit). Default path unchanged.
- `execution/regime_explainer.py` reports `computed_at` and `data_as_of`, warns when stale.
- `execution/agentic_preflight.py` (flag `AGENTIC_PREFLIGHT_REGIME_CHECK_ENABLED`, still off by
  default): BUY vetoes `regime_data_stale` (> `REGIME_DATA_MAX_AGE_DAYS` = 5 calendar days;
  a long weekend is 4) and `regime_data_age_unknown`; new limits keys. SELLs never vetoed.

## 4. Smaller honesty fixes
- `pipeline/production_steps.py`: unscored symbols' Edge Ratio is NaN (`MISSING_EDGE_RATIO`),
  not 0.0. Decisions proven unchanged (the vectorized input keeps an explicit, commented
  `fillna(0.0)` at the decision point; `edge_garch` scores only `edge > 0`); snapshot emits null.
  Test: `tests/test_production_steps_edge_ratio_missing_is_nan.py`.
- `regime/hmm_regime.py::compute_diagnostics`: degenerate-state Sharpe is None, and the
  docstring says the per-state stats are in-sample/smoothed.
- `observability/trade_postmortem.py`: rotated logs read oldest→newest; MFE/MAE matched with
  `isclose(rel 1e-4, abs 1e-6)`; genuinely different values report the newest with
  `logged_values_varied` and the range.
- `data/market_data.py::YFinanceProvider.get_latest_trade`: None when the last bar isn't
  today's US/Eastern session (matches its docstring).
- `execution/agentic_cycle.py`: `notional_cap_unset` no longer counted as a risk-gate check.

## Found, not fixed (needs the operator)
- Vectorized vs per-ticker scoring disagree on the same rows (e.g. HOLD 38 vs STRONG BUY 80
  in the test fixture); the per-ticker path is the fallback when vectorized scoring fails.
- Many other `0.0` defaults in `StrategyEvalStep` scoring inputs (ATR, MACD, Sortino,
  drawdown, RS, GARCH vol, fallback fundamentals, `position_size=10000`, benchmark return
  0.02); `validation/regime_diagnostics.py` Sharpe/Sortino 0.0 fallbacks; `compute_diagnostics`
  AIC/BIC ±inf → invalid JSON `Infinity`. Changing scoring inputs changes trading behavior.
- `execution/agentic_inputs.py` capture hook could also skip while a dry run is active
  (defense in depth; the two-way exclusion already prevents the overlap).
- The FRED macro snapshot's own as-of is not reported (`fetch_macro_raw` drops the index).

## Verification
See the PR description for the `make local-ci` table.
