# Regime-adaptive PR C: point-in-time HMM series and the paper-rules replay (walkthrough)

Plan: `/Users/kevinlee/.claude/plans/swift-purring-bubble.md`, section "PR C". Branch
`regime-pit-validation`, rebased on origin/main after PR A (#1227) and PR B (#1224) merged. Real runs: checklist in
`.claude/regime_adaptive_pr_c_pit_validation_task.md`. No result numbers are recorded yet.

## What

1. `validation/pit_hmm_regime.py` — a point-in-time HMM regime series.
2. `validation/paper_rules_replay.py` — a position-level replay of
   `main_orchestrator._execute_broker_orders` for `main_pipeline`, the V1 calibration choice and
   the diagnostics.
3. `scripts/refresh_validations.py` — the score panel split out of `_build_signal_replay_adapter`
   (memoized per run), the paper-rules adapters, seven registry entries, and a diagnostics side
   report.

## 1. Point-in-time HMM series

- **Window.** The daemon's HMM sees `ctx.tech_raw["SPY"]`, which
  `DataEngine.fetch_technical_raw_cached` serves from
  `HistoricalStore.get_bars_bulk(lookback_days=settings.BARS_BACKFILL_DAYS)`: the trailing N
  calendar days (`date >= now - N`). The macro history is not trimmed. So for date t the replay
  takes SPY in `[t - N days, t]` and builds the features from that window alone, which also drops
  the 20-day vol warm-up inside each window, as live. N = `settings.BARS_BACKFILL_DAYS`; the live
  `.env` sets 400 (the field default is 504).
- **Refits.** One long-lived detector gets each date's window in order. `fit()`'s own gate refits
  every `HMM_RETRAIN_FREQ_DAYS` calendar days, warm-started, as the warm daemon does. Settings
  come from `settings.HMM_*`, seed 42.
- **Read-outs.** Raw = `predict_proba(window)["risk_on_probability"]` (today's live value with the
  calibration flag off). Calibrated = production's `calibrated_regime(window, T, k, w)` per cell.
  Also recorded: fit id/date, the refit flag, the outgoing fit's label on refit dates (for the
  relabel rate), and the tiering's `ambiguity_reason`.
- **Speed.** `calibrated_regime` runs a full forward pass per call, and scipy's `logsumexp`
  dominates (profiled: about 37 ms per pass). `_FilterMemo` shadows `filtered_posteriors` on the
  instance, so the six cells share three passes (one per T). It returns production's own arrays,
  and the readings are unchanged (the fresh-detector parity test compares a T=5 cell).
- **Cache.** Parquet + JSON under `LOCAL_DATA_ROOT/cache/pit_hmm/`, keyed by a sha256 of the data
  fingerprint, settings, cells, w, window, date range and a version. Atomic writes.
- **Disclosed differences.** One reading per completed session. One warm chain (live cold-fits
  after a restart). VIX for t used at t's close (FRED posts it before the next-open fill).

## 2. Paper-rules replay

- **Rules mirrored.** BUY at score >= 55 (`strategy_engine.py`: `55 <= score < 75` BUY, `>= 75`
  STRONG BUY); RISK REDUCE below 35; the kill switch turns BUY into HOLD; not held; weight > 0;
  quantity = weight x equity / price; a buy beyond cash is rejected (`PaperAccountStore.apply_fill`
  has no margin); the only exit is RISK REDUCE (V3 adds the stop).
- **Weight.** `volatility_target_weight(EWMA vol, VOL_TARGET, MAX_LEVERAGE)` x multiplier, clamped
  to `MAX_POSITION_WEIGHT`, then the uniform gross cap over every priced universe name, as
  `_apply_portfolio_gross_cap` does over the whole dashboard. GARCH is approximated by the replay's
  EWMA vol. The live Kelly path and the cold-start probe are not modelled.
- **Regime.** NaN multiplier -> size 0. Gate: risk-off > `HMM_RISK_OFF_BLOCK_THRESHOLD` blocks new
  entries; None passes, as `hmm_regime_check` does. The kill switch is the DTO's own property with
  the variant's reading, so the RECESSION agreement is modelled. **Not modelled:** the RISK ON ->
  NEUTRAL downgrade's effect on `macro_regime`'s score (that would need a second score panel).
- **Timing.** Decide at close t, fill at the open of t+1, mark at closes.
- **Costs (one path only).** `TieredCostModel.calculate_cost` per fill, deducted from cash, which
  is what `FMPPaperBroker` charges. Trials declare `turnover=0.0`, so the harness's flat
  `_apply_cost_model` charges nothing on top. Chosen over the harness path because a
  position-level replay knows each fill's notional, and it matches the paper ledger.
- **Order.** Production drains BUYs in `set()` order; the replay uses
  `sha256("<fill date>|<SYMBOL>")`. Capped variants: weight desc, that hash, symbol (as PR B).
- **Variants.** V0 raw; V1 calibrated; V2 = V1 + 3/day + 2/sector (UNKNOWN capped); V3 = V2 +
  2.5 x ATR14 stop (entry ATR, current ATR fallback), price-ratio guard 0.5-2.0, 5-calendar-day
  cooldown; N = SPY > SMA200 and VIX < 25, multiplier 1; NONE. PR B (#1224) is on main: the
  sector buckets (`normalize_sector`, UNKNOWN) and the stop's 0.5-2.0 guard are imported from
  `execution/paper_entry_rules.py`; the cap sizes, multiple and cooldown are this study's
  pre-registered values; the tie-break builds PR B's exact `"<date>|<SYMBOL>"` key (pinned).
- **V1 calibration (pre-registered, before any return is seen).** For each cell in T in {1, 5, 20} x
  k in {1, 5}, w = 0.5: bucket the readings whose forward 20-session window ends before 2025-01-01
  by risk score (edges 0, .2, .4, .6, .8, 1), mean forward SPY max drawdown per bucket with >= 20
  readings, Kendall tau between bucket order and that mean. Pick a monotone cell (means never fall,
  >= 2 buckets) with the highest tau, ties to the smallest T then k. **No monotone cell -> V1, V2
  and V3 are not built and error out honestly; `paper_rules_family` then errors too** (its
  n_trials is pre-registered as six; it is never run partial).
- **Diagnostics.** Exposure, entries per day (mean, mean on entry days, max, top-day share),
  turnover, counters (cash rejections, cap skips, stops...), gate and label flips per year,
  labels_ambiguous rate, relabel rate, deltas vs V0, and the 2018Q4 / 2020-02..06 / 2022 / 2025
  windows with coverage stated.

## 3. Wiring and the DSR trial count

- The harness counts trials as the number of configs `strategy_fn` returns (`n_trials =
  len(full_trials)`) and measures the Sharpe variance across them. So the family is one entry,
  `paper_rules_family`, returning all six variants as trials: n_trials = 6, PBO across them, DSR
  deflated for six. Each variant is also registered alone (one trial) for its own Sharpe and MaxDD;
  **its own DSR is single-trial, so the family's DSR/PBO is the one to cite.** The harness was not
  changed.
- Shape-2 adapters (a callable `strategy_fn`, like `lgbm_ranker`); the registry turnover 0.02 is
  documentary only (the registry test requires > 0).
- `_validate_single_strategy` copies `strategy_fn.diagnostics` into the summary as
  `paper_rules_diagnostics` and writes `<output_dir>/<strategy>_paper_rules_diagnostics.json`.
- `run_validations` opens `signal_replay_panel_memo()`: the panel and the simulation run once per
  run. Outside that scope (tests, direct calls) every call computes fresh, so the existing tests
  that patch inputs between calls on the same closes are unaffected.
- `cli_introspect/command_manifest.json` was regenerated (registry keys).
- **Preflight side effect.** `scripts/preflight_check.py::check_validation_reports` judges every
  registered strategy, so the seven new ids show as "no validation report" until the runs exist,
  and as `deployable=False` if they fail. That check already fails today (several registered
  strategies are `deployable=False`), so no passing gate turns red.

## Balanced-blend byte-identity

`tests/fixtures/signal_replay_adapter_reference_pre_pr_c.py` is a verbatim copy (comments and
docstring stripped) of the pre-PR-C `_build_signal_replay_adapter`. The test execs it with the live
module's globals, so both run the same signal modules under the same mocks, and compares X, y and
the return series exactly. It was also checked in-session against an output captured from the
unmodified code before the refactor (`IDENTICAL`).

## Tests (real output)

- `tests/test_pit_hmm_regime.py`: 13 passed.
- `tests/test_paper_rules_replay.py`: 39 passed.
- Existing, re-run one file at a time: `test_refresh_validations.py` 149 passed;
  `test_validation_signal_replay.py` 24; `test_refresh_validations_sahm_window_2026_11.py` 18;
  `test_command_manifest_freshness.py` 3; `test_build_command_manifest.py` 8;
  `test_validation_macro_regime.py` 23 passed, 1 skipped.
- `make local-ci` was NOT run (memory rule for this task: targeted files only).

## Smoke run (plumbing only, NOT evidence)

V0 and V1 through `run_validations` on SPY + AAPL, MSFT, JPM, XOM, JNJ, 2023-01-03..2025-11-19,
`BARS_BACKFILL_DAYS=400`, bars through the CompositeProvider's yfinance fallback (this worktree has
no FMP key), reports and PIT cache in the scratchpad, `record_to_history_db=False`. 37.6 s.

- V0: harness ran; replay span 2025-01-06..2025-11-19 (the panel's 504-row warm-up leaves about 11
  months). 3 entries, 88 cash rejections, gate blocked 72% of days, kill switch 12 days, 46 refits,
  relabel rate 6.5%, label flips about 12.7/yr. Sharpe 1.84, MaxDD 2.1%, n_trials 1 — meaningless
  on 3 trades and 5 names.
- V1: not built. **No calibration cell was monotone:** at every (T, k) the readings stayed
  saturated (only the 0-0.2 and 0.8-1.0 buckets populated, even at T = 20), and the high-risk
  bucket's mean forward drawdown (0.0252) was slightly below the low-risk bucket's (0.0262) on
  this short sample. 14% of pre-2025 readings were ambiguous. The fail-closed path worked.

## Rollback

Nothing live reads these modules. Reverting the PR removes the seven registry entries (regenerate
the command manifest) and restores the in-function score loop.
