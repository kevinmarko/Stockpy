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
  every `HMM_RETRAIN_FREQ_DAYS` calendar days. Each refit starts EM cold
  (`PitHmmConfig.warm_start_refits=False`, added after the first real run on 2026-11-20 showed a
  single 20-year warm chain stuck in a degenerate fit). Settings come from `settings.HMM_*`, seed 42.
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

## Follow-up commit: independent-review fixes (B1, I1-I5, nits)

- **B1 FRED lag.** `PitHmmConfig.macro_lag_sessions` (default `DEFAULT_MACRO_LAG_SESSIONS = 1`, in
  the cache key): the HMM uses macro observations dated <= the SPY session one session before t, so
  the features end at t-1 as live (FRED posts daily series 1-2 business days behind;
  `build_feature_matrix` drops SPY rows without VIX). The same lag moves the replay's kill-switch /
  regime DTO (`regime_inputs(..., macro_lag_sessions, calendar)`) and N's VIX gate. The score
  panel's own macro inputs (the `macro_regime` module) are NOT lagged: they are shared with
  `signal_replay_balanced_blend`, which must stay byte-identical; disclosed. Sensitivity: V0 and N
  re-run at lag 0 and lag 2 (`macro_lag_sensitivity`; raw-only PIT series, so cheap). Docstring fixed.
- **I1 calibration.** A cell now needs >= 3 populated buckets of >= 30 readings, non-falling means
  AND Kendall tau >= 0.8; otherwise V1-V3 fail closed. `effective_trials = 11` (six variants plus the
  five unpicked cells); `selection_and_dsr` recomputes every variant's full-sample DSR with 11 trials
  (`validation.metrics.deflated_sharpe_ratio`, cross-variant Sharpe variance; the harness is
  unchanged and its own family DSR stays CPCV with n_trials = 6). V1-V3 headline numbers are also
  reported from 2025-01-01 (out of sample for the calibration choice).
- **I2 authority.** `selection_and_dsr.harness_selected_variant` = the argmax of full-sample Sharpe,
  which is the harness's own full-sample pick (turnover 0.0, same returns). Every variant's
  diagnostics carry `deployable_authoritative: false` with "cite the family".
- **I3 survivorship.** `SURVIVORSHIP_NOTE` in `family_diagnostics`, here, in the task file and in
  both doc placeholders.
- **I4 fidelity.** (a) Scores rounded like live (`rounded_scores`, equal to `int(round(x))`;
  tested at the .5 boundaries). (b) The risk gate's portfolio-heat and daily-loss BUY blocks are
  modelled at the daily decision (`MAX_PORTFOLIO_HEAT`, `DAILY_LOSS_LIMIT_PCT`); correlation is
  inert live and skipped. (c) `FIDELITY_NOTES` lists: the 14/18-module score scale with the replay's
  BUY-signal rate per day (`buy_signals_per_day_*`, to compare with the ~15-29 live BUYs/cycle);
  the vol-target x n/30 scale-in and Kelly switch not modelled; **the paper ledger credits no
  dividends** (no dividend handling in `data/paper_account_store.py` or
  `execution/fmp_paper_broker.py`), while replay prices are dividend-adjusted, so replay returns
  are overstated by about the dividend yield; stops and exits checked on daily closes.
- **I5 cache.** The PIT cache key includes a sha256 of `regime/hmm_regime.py` and the hmmlearn
  version.
- **Nits.** Sector caps count positions open at cycle start, including ones exiting that cycle (as
  live `build_entry_budget` does); counters `held_score_missing_position_days` and
  `held_at_end_score_missing`; harness `turnover` = 0.0 disclosed; `_compute_paper_rules_family(...,
  cache=False)` for synthetic replays; daily-close stop noted.
- **Merge.** `origin/main` (#1220) merged, not rebased (merge commit `2ce3adec3`; no conflicts).

**Tests after these fixes (real output, one file at a time):** see the commit report.

**Smoke re-run (V0 only, plumbing, NOT evidence; same setup as above, 34.0 s).** V0: 3 entries,
1 RISK REDUCE exit, 23 cash rejections, gate blocked 93.6% of days at lag 1 (it was 71.8% with VIX
used at t), kill switch 12 days, heat/daily-loss 0 days, 45 refits, relabel rate 8.9%, label flips
about 4.6/yr, BUY signals about 2.7/day of 5 names. Sharpe 1.57, MaxDD 2.0% (n_trials 1, 3 trades:
meaningless). V1-V3: no cell passed (only the two end buckets populated; reason
`fewer_than_3_populated_buckets`). Lag sensitivity on 2025 only: V0 Sharpe 1.84 (lag 0) / 1.57
(lag 1) / 1.60 (lag 2); N -0.21 at lag 0 and 2 (15 entries, 68% exposure). Family selection not
computed (family incomplete), as designed.

## Follow-up commit: V1 measures the shipped flag; V3R added

- **V1 = the flag as it would ship.** If a grid cell passes the strengthened calibration test, V1
  uses it. If none passes, V1 (and V2/V3) use the flag's SHIPPED defaults, read from the `Settings`
  field defaults (not this machine's `.env`): `HMM_CALIBRATION_TEMPERATURE = 1.0`,
  `HMM_CALIBRATION_SMOOTHING_SESSIONS = 1`, `HMM_SIDEWAYS_RISK_WEIGHT = 0.5`
  (`resolve_calibration_cell`). `calibration_test: {passed, reason, cell_used, cell, statement}` is in
  `family_diagnostics` and in each calibrated variant's diagnostics; a failed test states that the
  calibrated risk score was not shown to be monotone with forward SPY drawdowns. The family now always
  completes. The shipped cell is added to the PIT cells if the grid lacks it; a shipped `w` different
  from the replay's pre-registered 0.5 raises (the series would need rebuilding).
- **V3R** (`paper_rules_v3r_raw_caps_stop`) = V0's raw HMM + 3 entries/day + 2/sector + 2.5 x ATR14
  stop with the 5-day cooldown: PR B's controls isolated from the calibration flag. Registered and in
  `paper_rules_family` (7 trials). `effective_trials = 7 + 5 = 12` (the five searched-but-unused
  cells still count, also when V1 falls back to the shipped default).
- Command manifest regenerated.

**Smoke run (V0, V1, V3R; plumbing only, NOT evidence; same tiny setup, 34.1 s).** No grid cell
passed, so V1 built on the shipped default (T 1, k 1, w 0.5) with `calibration_test.passed = false`;
the family completed (`errors` empty). V0: Sharpe 1.57, MaxDD 2.0%, 3 entries, gate blocked 93.6%.
V1: Sharpe 1.30, MaxDD 2.2%, 3 entries, 120 cash rejections, gate blocked 65.9%, ambiguous 2.3%,
relabel rate 0. V3R: Sharpe 1.59, MaxDD 2.1%, 2 entries, no stop fired. 12-trial diagnostic DSRs:
V0 0.64, V1/V2/V3 0.54, V3R 0.64, N 0.09, NONE 0.12; harness-selected variant V3R. Five names and
under a year: these numbers say nothing about the strategy.
