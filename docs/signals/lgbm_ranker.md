# Signal: `lgbm_ranker`

**File:** `signals/lgbm_ranker.py`
**Default weight:** 0.10
**Score range:** `[-1.0, +1.0]`
**Regime gate:** Always active
**Status:** **Dormant by default** — contributes a neutral `0.0` until a model is trained and deployed.
**Pilot:** [`ml-cross-sectional-rank`](../../pilots/catalog.py) (added 2026-08) — joined to the
`STRATEGY_REGISTRY["lgbm_ranker"]` backtest below. **This is a methodology gate, not the live
model's own gate**: the two are deliberately independent. `STRATEGY_REGISTRY["lgbm_ranker"]`
genuinely retrains a fresh `LGBMCrossSectionalRanker` per CPCV fold on real point-in-time
features (native MultiIndex CPCV, PR #648) to ask "does this approach generalize
out-of-sample on this universe?" — it does **not** load or evaluate the single persisted
`ml/models/lgbm_latest.pkl` artifact the live signal module actually loads via
`load_latest()`. The live signal module itself stays **exactly as dormant as before** until
`ml/registry.yaml` independently records `deployable: true` for the currently-trained artifact
(via `scripts/train_lgbm.py`'s own DSR/PBO gate — see "Training & Activation" below) —
passing the Pilot's backtest does not, by itself, activate the live module. See the
**Backtest Validation** section below for the real measured numbers and honest scope caveats.

---

## Rationale

A LightGBM gradient-boosted ranker is a non-linear, cross-sectional complement to the
linear factor signals (`multifactor`, `cross_sectional_momentum`). Tree ensembles capture
interactions between features (e.g. "momentum *only when* volatility is low") that a
weighted z-score sum cannot. This module is a thin `SignalModule` wrapper around
`ml/lgbm_ranker.LGBMCrossSectionalRanker`, plugging the trained model into the standard
two-phase signal-aggregation pipeline as **one modest input among many** — never an
override of the rules-based stack.

The deliberately small default weight (0.10, vs 10–45 for the established signals) reflects
that a learned ranker is only trustworthy after out-of-sample validation at > ~200 dates
(`cpcv_dsr`, `pbo` gates in `ml/registry.yaml`).

---

## Signal Logic

Two-phase cross-sectional pattern:

1. **`pre_compute(universe_df, context)`** — runs once per cycle. Loads the latest
   persisted model via `LGBMCrossSectionalRanker.load_latest()`, builds the point-in-time
   feature matrix (`ml/feature_engineering.build_pit_feature_matrix`), scores the whole
   cross-section, and stores per-ticker ranks in `context.lgbm_scores`
   (`{ticker -> rank ∈ [0, 1]}`). `ml/lgbm_ranker.py::predict_score` normalises the raw
   model scores as `(rank - 1) / (N - 1)` (NaN for fewer than 2 tickers, which `compute()`
   maps to neutral). Until 2026-11-18 it used `rank(pct=True)`, in [1/N, 1], which biased
   the mean score by +1/N and scored a one-ticker cross-section +1.0.
2. **`compute(row, context)`** — maps the stored rank to a score:
   ```
   score = clip(2 * (rank - 0.5), -1, +1)
   ```
   rank `1.0` → `+1.0` (top of the cross-section), rank `0.0` → `-1.0`, rank `0.5` → `0.0`.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| **No trained model** (the default — `ml/registry.yaml` ships `deployable: false`, `trained_date: null`) | `load_latest()` raises → caught → **`lgbm_scores` stays empty** and `compute()` scores every ticker a neutral 0.0 (rank 0.5 default). Logged at INFO (not WARNING — an untrained model is the documented default, not an error). The feature build is skipped entirely. |
| Feature matrix build fails | Caught → `lgbm_scores` stays empty, every ticker scores neutral 0.0 (logged WARNING). |
| `predict_score` raises | Caught → `lgbm_scores` stays empty, neutral 0.0 (logged WARNING). |
| Ticker absent from `lgbm_scores` | `compute()` defaults to rank `0.5` → score `0.0` — no fabricated exposure (CONSTRAINT #4). |
| `NaN` / non-finite predicted rank | Dropped from `lgbm_scores` (only finite, model-predicted ranks are kept), so `compute()` scores it `0.0`. |
| Not deployable per `ml/registry.yaml` (the shipped default) | No model load, feature build or predict; `lgbm_scores` stays empty, neutral 0.0. Until 2026-11-26 every no-measurement branch filled the dict with a placeholder `0.5` per ticker, which read as model output: [`docs/known_issues/lgbm_ranker_placeholder_scores_2026_11.md`](../known_issues/lgbm_ranker_placeholder_scores_2026_11.md). |

Because the default deployment has no trained model, this module is a guaranteed **`0.0`
contribution** to `final_score` until a model is trained, validated, and committed to
`ml/models/lgbm_latest.pkl` + marked `deployable: true` in `ml/registry.yaml`.

---

## Training & Activation

Monthly retraining is the **caller's** responsibility (a scheduled job or
`main_orchestrator.py`), not this module — it only *loads* the latest persisted model.
Activation path:

1. Train + validate via `ml/lgbm_ranker.LGBMCrossSectionalRanker` (CPCV; gate on
   `DSR > 0.95`, `PBO < 0.5`).
2. Persist to `ml/models/lgbm_latest.pkl`; update `ml/registry.yaml`
   (`trained_date`, `cpcv_dsr`, `pbo`, `deployable: true`).
3. Next cycle, `pre_compute` loads it automatically and the module starts contributing a
   real `±0.10`-weighted cross-sectional ranker score.

---

## Empirical Notes

- The module is **registered and wired** so that the day a validated model lands, it
  activates with zero code changes — but until then it is provably score-neutral.
- Covered by `tests/test_lgbm_ranker_signal.py` (registration, registry/weight
  consistency, rank→score map, neutral-when-no-model) and `tests/test_model_interface.py`
  / `tests/test_lgbm_purged_integration.py` (the underlying `ml/lgbm_ranker` model).

---

## Backtest Validation (`STRATEGY_REGISTRY["lgbm_ranker"]`, 2026-08)

**New `STRATEGY_REGISTRY` entry** (`scripts/refresh_validations.py::_build_lgbm_ranker_adapter`),
joined to the `ml-cross-sectional-rank` Pilot. This is a genuinely different kind of adapter from
every other entry in the registry: instead of replaying one fixed, precomputed return series
across CPCV folds (which would leak — a model fit once on the full history and then "OOS"-scored
on slices of that same history has already seen every fold's test data), it RETRAINS a fresh
`LGBMCrossSectionalRanker` on each fold's own training rows via
`ranker.train(X_tr, y_tr, t1=t1_tr, use_native_multiindex_cv=True)` — the first production caller
of PR #648's native `(date, ticker)` MultiIndex CPCV path, with a real ~21-trading-day forward-
return `t1` (not a synthesized default).

**Real, measured result** (live yfinance data, `python -m scripts.refresh_validations
--strategies lgbm_ranker --start 2015-01-01 --end 2024-12-31 --json`, run 2026-08-07):

| Metric | Value | Gate | Result |
|---|---|---|---|
| Sharpe (net) | **−0.334** | > 0.50 | ❌ FAIL |
| PBO | 0.000 | < 0.50 | ✅ |
| DSR | 1.000 | > 0.95 | ✅ |
| MaxDD | 3.68% | < 30% | ✅ |
| `deployable` | **False** | | |

Actual window used: **2019-01-02 → 2024-11-25** — the CLI was asked for 2015-2024, but the
adapter internally bounds its OWN feature-panel build to the last ~6 years of the requested
range (`_build_lgbm_ranker_adapter`'s own docstring, "Bounded window" — the same computational-
feasibility reasoning `forecast_direction_arima_hw` already documents for its own bounded 5-year
window), so the harness's `X.index[0]`/`X.index[-1]` self-report this narrower effective window.

**Honest read**: PBO/DSR/MaxDD all clear their gates comfortably, but net-of-cost Sharpe is
**negative** — the top-minus-bottom-half long-short book genuinely lost money after
`TieredCostModel` transaction costs over this window. This is a real, measured result, not a
data or wiring bug (the adapter's own unit/network tests confirm real training and real,
finite long-short returns per fold — see `tests/test_validation_lgbm_ranker_registry.py`). A
few honest, evidence-adjacent factors likely contributing (not verified as THE cause, since no
counterfactual re-run was performed to isolate them individually — stated as plausible, not
proven):

* **Single hyperparameter candidate.** Unlike `scripts/train_lgbm.py::compute_cpcv_metrics`'s
  own `_CANDIDATE_PARAMS` (3 configs), this adapter trains exactly ONE fixed
  `LGBMCrossSectionalRanker(purged_kfold_splits=3, embargo_pct=0.0)` config per fold — `n_trials=1`
  in the JSON summary. DSR with a single trial is a weak statement (no selection-bias correction
  is actually exercised); PBO=0.0 with one trial is close to structurally guaranteed rather than
  a meaningfully passed gate. This is an honest limitation of this adapter's current design, not
  a fabricated pass.
* **Bounded, proxy-OHLCV feature panel.** The 6-year window (vs. other adapters' full 2005-2024)
  and the `_ClosesOnlyDataEngine` proxy (`High`/`Low`/`Volume` synthesized around real Close —
  see the adapter's own docstring) mean the ranker never sees genuine intraday range or real
  volume, and trains on materially less history than a live monthly-retrain cadence would
  accumulate over years.
* **No point-in-time fundamentals** (`historical_store=False`) — `book_to_market`/
  `earnings_yield`/`quality_factor_score`/`low_vol_score` are NaN-filled to 0.0 at train time for
  every row in this backtest (verified: the trained model's feature list includes all of
  `ml.feature_engineering.FEATURE_COLUMNS`, but the four fundamental columns carry no real signal
  here), removing roughly a third of the live signal's intended feature set.
* **`turnover=0.03`** is a reasoned estimate (matching `cross_sectional_momentum`/
  `relative_strength_xsec`'s own daily-rebalance figure), not measured directly from this
  adapter's own weight series — a real measurement was not performed for this entry. (Since 2026-12-28 each fold
  measures it from the ranker's own long and short books; the numbers above were made with 0.03.)

**Not a contradiction of the module's live status**: `signals/lgbm_ranker.py` was already, and
remains, dormant by default (neutral `0.0` contribution) until `ml/registry.yaml` independently
records `deployable: true` for a trained artifact via `scripts/train_lgbm.py`'s own gate — this
backtest exercises a DIFFERENT question (does the methodology generalize on this universe with
these features?) and answers it honestly: not yet, on this measurement. No number above is
fabricated; a future re-run with multiple hyperparameter candidates, the full universe/window,
and/or real point-in-time fundamentals could plausibly move this result but was not performed
here — see `docs/VALIDATION_STRATEGY_FIX_LOG.md`'s 2026-08 entry for the full writeup and
`tests/test_validation_lgbm_ranker_registry.py` for the adapter's own regression coverage.


### 2026-08-18 Full Validation Run (`lgbm_ranker`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 1.5141 |
| **PBO** | 0.0000 |
| **DSR** | 0.9506 |
| **Max Drawdown** | 2.33% |
| **Deployable** | ✅ True |

### 2026-08-21 addendum: tiered universe widening — a genuine regression, not yet fixed

`STRATEGY_REGISTRY["lgbm_ranker"]`'s universe changed from `_XSEC_UNIVERSE_30` (30
hardcoded names, no SPY) to `_XSEC_UNIVERSE_CAPPED` (100 names, no SPY) — a
deterministic, alphabetically-sorted slice of the real S&P 500 roster sourced live from
`universe_engine.get_sp500_constituents()`, capped at 100 because this adapter's genuine
per-CPCV-fold LightGBM retrain is one of the three adapters whose cost scales with
ticker count (unlike `cross_sectional_momentum`/`relative_strength_xsec`, which moved to
the full ~500-name tier).

**Re-running the harness against the widened universe surfaced a real, measured
regression, not a "no edge" result**:

| Metric | Before (30-name universe, 2026-08-18) | After (100-name universe, 2026-08-21) | Gate |
|---|---|---|---|
| Sharpe | 1.514 | — (null) | > 0.50 ❌ |
| PBO | 0.000 | 1.000 | < 0.50 ❌ |
| DSR | 0.951 | 0.000 | > 0.95 ❌ |
| MaxDD | 2.33% | 0.0% | < 30% (uninformative — see below) |
| `deployable` | True | **False** | |

**What actually happened**: `python -m scripts.refresh_validations --strategies
lgbm_ranker ... --start 2005-01-01 --n-cpcv-splits 15 --n-test-splits 4 --workers 1
--json` (2026-08-21) logged `[LightGBM] [Fatal] Number of rows <N> exceeds upper limit
of 10000 for a query` **5,476 times**, exclusively during the `lgbm_ranker` validation
window, with `N` ranging 11,666–29,398 (scaling with each CPCV fold's training-panel
size). Every per-fold `ranker.train(...)` call failed outright as a result. The
`PBO=1.000`/`DSR=0.000`/`Sharpe=None`/`MaxDD=0.0%` numbers above are the harness's own
all-folds-failed sentinel output — CONSTRAINT #6's fail-closed behavior working exactly
as intended — not a genuine backtest measurement of the strategy losing its edge on a
wider universe. The 100-ticker `_XSEC_UNIVERSE_CAPPED` panel's per-fold row count now
crosses whatever internal LightGBM 4.7.0 query-size limit is triggering this; the exact
mechanism (a `lambdarank`/ranking-objective internal constraint, not a licensing limit —
this is the stock open-source MIT-licensed `lightgbm==4.7.0` wheel, confirmed via `pip
show`) was not root-caused further as part of this documentation pass.

**Not fixed here — a real, disclosed follow-up**: either shrink this adapter's own
universe/window further (independent of the shared `_XSEC_UNIVERSE_CAPPED` tier the
other two expensive-tier adapters still use successfully), or find and raise/avoid the
LightGBM row limit. `lgbm_ranker` was already, and remains, `deployable=False` either
way (this backtest question is separate from the live signal module's own dormant
status — see above), so this regression does not change any live deployability status,
but the FAIL reason is now "training crashed" (this entry), a different failure mode
from either prior real result on record for this strategy — the original 2026-08 entry
above's honest measured loss (net-of-cost Sharpe -0.334, a real backtest result) and the
2026-08-18 entry's `deployable=True` (Sharpe 1.514) PASS — and should not be conflated
with either of them until this is fixed and re-run. See
`docs/VALIDATION_STRATEGY_FIX_LOG.md`'s 2026-08-21 entry for the full cross-strategy
writeup.

### 2026-08-21 follow-up: crash root-caused and fixed — but the resulting number still isn't a clean measurement

The crash above **is fixed and verified**, superseding the "not root-caused further"
note above. Root cause: `ml/lgbm_ranker.py::LGBMCrossSectionalRanker.train()` computed
a correct per-date LambdaRank query-group array but never passed it to LightGBM — every
fit used `group=[len(y)]`, treating the entire fold/panel as ONE query. Wrong even when
it doesn't crash (ranks tickers against other dates' tickers, not just same-date peers),
and at 100 tickers the single query's row count crossed LightGBM's real internal
~10,000-row-per-query limit. **This also affects the real production training path**
(`scripts/train_lgbm.py`, the `ml-cross-sectional-rank` Pilot) — see
`docs/known_issues/lgbm_ranker_query_group_bug.md` for the full write-up, fix, and test
coverage (`tests/test_lgbm_ranker_native_cv.py::TestPerDateQueryGroups`, including a
real, non-mocked 11,250-row reproduction that crashed before the fix and now trains
cleanly).

Re-running `lgbm_ranker`'s full validation post-fix (`--n-cpcv-splits 15
--n-test-splits 4`, all 1365 CPCV paths, same command as above) completed without a
single crash — but reported `sharpe=24.886`, `max_drawdown=0.36%`, `pbo=0.000`,
`dsr=0.696` (`deployable=False`, DSR still well under the 0.95 gate). **A Sharpe of
~25 is not a trustworthy number and is deliberately NOT presented as this strategy's
real measured performance.** Investigation traced it to (at least) two compounding,
pre-existing effects independent of the query-group fix, neither introduced by it:

1. **`settings.VALIDATION_HARNESS_OOS_GATE_ENABLED` is `False` (this repo's current
   default)**, so the reported `sharpe`/`max_drawdown` came from
   `self.strategy_fn(X, y, X, y)` — an IN-SAMPLE evaluation (test set identical to the
   training set) — exactly the already-documented integrity gap in this file's own
   2026-08-08 entry above, where `lgbm_ranker`'s in-sample Sharpe of 2.702 was shown to
   collapse to a genuinely-OOS 0.308. That gap is real and already on record; it was
   never re-verified for `lgbm_ranker` at the new 100-ticker universe.
2. **A newly-found, distinct annualization-frequency bug**: `validation/metrics.py`'s
   `sharpe_ratio(returns, freq=252)` unconditionally assumes daily observations for
   every strategy in the registry, with no mechanism for an adapter to declare its own
   observation cadence. `lgbm_ranker`'s own return series
   (`scripts/train_lgbm.py::_long_short_returns`) is a ~21-trading-day forward
   long-short spread per panel date (matching the adapter's `horizon_days=21` training
   target) — a monthly-ish cadence, not daily. Verified directly against this run's own
   `equity_curve` (120 points, ~20/year, not 252/year): compounding the curve's own
   per-step returns and annualizing by `√252` reproduces ≈26.3, matching the reported
   24.886 almost exactly. This is a harness-wide gap (any adapter whose return
   observations aren't literally daily is subject to it), not specific to this fix,
   but `lgbm_ranker` is the first adapter observed to expose it this dramatically.

Both are being addressed as a dedicated harness fix (annualization-frequency handling
in `validation/metrics.py`/`validation/harness.py`) — see
`docs/VALIDATION_STRATEGY_FIX_LOG.md`'s follow-up entry once that lands for the real,
clean post-fix numbers. Until then, `lgbm_ranker`'s Sharpe/DSR should be read as
**"crash fixed, magnitude not yet trustworthy"** rather than either a pass or a
measured fail — `deployable=False` is the one conclusion that holds regardless (DSR
0.696 is well under 0.95 even at this inflated Sharpe).


*Note: The 2026-08-17 run verifies stability following a systemic parser fix. The `Deployable: False` outcome and its underlying causal reasoning remain exactly as previously documented.*

### 2026-08-21 follow-up: annualization-frequency fix lands — the Sharpe=24.886 number is now understood and being re-measured

The second of the two compounding effects the entry above identified is now fixed.
`validation/metrics.py` gained `infer_annualization_freq(returns, default=252)`, which
infers periods/year from a returns Series' own `DatetimeIndex` median consecutive-
observation gap instead of every `STRATEGY_REGISTRY` adapter silently assuming daily
observations — see `docs/VALIDATION_STRATEGY_FIX_LOG.md`'s dedicated 2026-08-21
annualization-frequency entry for the full mechanism, the 29-strategy cadence survey (28
daily, only `lgbm_ranker` sparse), and the regression-safety verification. `StrategyValidationHarness.run()` computes this once per call from `y` and threads it through
every Sharpe/Sortino/Calmar/DSR site — for `lgbm_ranker` specifically, this replaces the
`sqrt(252)` this file's prior entry showed reproducing the inflated ≈24.9/≈26.3 Sharpe with
the correct `sqrt(~20)`-scale annualization matching this strategy's real ~21-trading-day
forward long-short spread cadence.

**A genuine re-run was started to get the real, corrected number** — not estimated, per
CONSTRAINT #4 — using the identical command/settings as the crash-fix run above:
```
python -m scripts.refresh_validations --strategies lgbm_ranker --start 2005-01-01 \
  --output-dir reports --n-cpcv-splits 15 --n-test-splits 4 --workers 1 --json
```
This is a genuinely expensive run (1365 CPCV paths, each retraining a real LightGBM model
— the only adapter in the registry that does, vs. every other adapter replaying a
precomputed return series) that took roughly 2 hours in the prior identical run
documented above, and **was still in progress, not yet complete, as of this writing**.
The real corrected Sharpe/MaxDD/PBO/DSR are **PENDING** — see
`docs/VALIDATION_STRATEGY_FIX_LOG.md`'s annualization-frequency entry for exactly how to
check on / retrieve the completed run's numbers, and update this section once they land.
What IS confirmed, independent of this specific run's completion: the fix's
bit-identical-for-daily-cadence claim was verified live against a real, different
`STRATEGY_REGISTRY` strategy (`rsi2_mean_reversion`) via a controlled A/B test holding
price data fixed across a pre-fix/post-fix comparison — so the annualization mechanism
itself is trusted; only `lgbm_ranker`'s own specific corrected number is still outstanding.
`deployable=False` is expected to remain unchanged (annualization/OOS-gate corrections
only ever reduce an already-inflated Sharpe/DSR, and DSR was already at 0.696, well under
the 0.95 gate, before this fix) — but this is stated as an expectation, not yet as a
measured result, until the run's own JSON summary confirms it.

### 2026-08-22 follow-up: training non-determinism fixed (missing random_state) — resolves the outstanding PENDING measurement

**The bug**: `ml/lgbm_ranker.py::_DEFAULT_PARAMS` had `feature_fraction=0.8`/`bagging_fraction=0.8`
(refreshed every iteration via `bagging_freq=1`) with no `random_state`/seed anywhere in the
module — every `lgb.LGBMRanker` fit was non-deterministic. Direct evidence: two CPCV runs
recorded in the durable `validation_runs` table over the IDENTICAL date window
(`2005-01-01` → `2026-08-21`) differed at the 6th significant digit of Sharpe
(`0.6752608019782934` vs `0.6752606339208121`) — small but real and non-zero, consistent with
unseeded subsampling averaged across many CPCV paths. Most of the LARGER Sharpe swings visible
in that table's full history for this strategy are a separate confound (different concurrent
worktree sessions invoking the validation CLI with different `--start`/`--end` windows into the
same shared DB table, not same-window non-determinism) — stated honestly: the seed bug's own
proven magnitude is smaller than the DB's raw scatter alone would suggest; this is not being
overclaimed as the explanation for every swing on record.

**The fix**: `ml/lgbm_ranker.py` gained `LGBM_RANDOM_SEED = 42` (matching the
the fixed-seed convention of the (now archived) CNN-LSTM worker) plus
`"random_state": LGBM_RANDOM_SEED`, `"deterministic": True`, `"force_row_wise": True` in
`_DEFAULT_PARAMS` — inherited by every `LGBMRanker` construction site in the codebase
(production training in `scripts/train_lgbm.py`, the validation adapter in
`scripts/refresh_validations.py`, and `ml/lgbm_ranker.py` itself), so this fixes BOTH the live
`ml-cross-sectional-rank` Pilot's production training path AND this backtest.

**Empirical proof**: `scripts/train_lgbm.py::run_training(offline=True)` called twice in-process
produced bit-identical `dsr=0.9812207805846127`, `pbo=0.14285714285714285`,
`mean_oos_sharpe=2.857031446734973`, `deployable=True` across both runs, plus a new permanent
regression test (`tests/test_lgbm_ranker_native_cv.py::TestReproducibility`) asserting
bit-identical `.predict()` output from two independently-trained rankers on identical input.

**Full canonical re-run status**: a real re-run of the exact command this file's existing
PENDING section already specifies was started (log at
`/tmp/validation_runs/lgbm_ranker_seedfix.log`, PID 16419) to finally resolve the outstanding
PENDING number from the entry above. **Still PENDING as of this entry** — confirmed running
(`ps -p 16419` shows the process alive, ~3 minutes elapsed and still on its first handful of the
1365 CPCV paths' per-fold `LGBMCrossSectionalRanker` fits as of the last log check) — see
`docs/VALIDATION_STRATEGY_FIX_LOG.md`'s matching entry (dated 2026-08-22) once it completes for
the real, corrected Sharpe/PBO/DSR/MaxDD numbers. No Sharpe/DSR/PBO/MaxDD/`deployable` value for
this specific re-run is stated here — per CONSTRAINT #4, nothing is fabricated, rounded, or
estimated ahead of the run's own completed JSON summary.

### 2026-11-18: horizon annualization, real forward returns, effective-T DSR — PENDING re-run

Four measurement bugs in how this strategy was validated were fixed; no gate, threshold, model or
feature changed, and **no re-run was possible in this environment** (no network/FMP), so no new
Sharpe/PBO/DSR/MaxDD is stated here.

1. **Annualization.** Each observation is a 21-trading-day forward long-short return sampled every
   5 trading days. Sampling-interval inference annualized with `365.25/7 ≈ 52.18`/yr; the 21-day
   horizon calls for `252/21 = 12`/yr. Sharpe was overstated `sqrt(52.18/12) ≈ 2.085`x — the
   2026-08 in-sample Sharpe of 2.702 above corresponds to ≈1.30 at the correct annualization
   (before items 2-4). The adapter now declares `strategy_fn.return_horizon_days = 21` and
   `sampling_step_days = 5` (`LGBM_RANKER_HORIZON_DAYS` / `LGBM_RANKER_STEP_DAYS` in
   `scripts/refresh_validations.py`), and the harness annualizes with `252/21`.
2. **Real returns, not rank × 0.02.** The long/short legs were the [0, 1] forward-return rank times an
   invented 0.02, so the compounded MaxDD (~2.9%) could never approach the 30% gate. The legs are now
   the mean REAL 21-day forward returns of the ranker's top and bottom halves
   (`ml/feature_engineering.py::build_forward_returns` on the panel's own `price_history`), so MaxDD is
   a real-return drawdown and can fail. MaxDD and the equity curve compound the overlapping-cohort
   series `r × 5/21` (each 5-day cohort carries 5/21 of capital for 21 days); compounding raw 21-day
   returns every 5 days would imply 4.2x gross leverage.
3. **Cost.** The `0.03`/day turnover cost is now charged for all 21 trading days each observation
   covers (`0.03 × 11 bps × 21 = 6.93 bps` per observation), not once (0.33 bps). Since 2026-12-28 the rate is the
   cost model's mid-cap side, 6.61 bps, and the turnover is measured per fold: up to 4.0 per 21 days (a full sale and
   rebuy of both legs), so at most 26 bps per observation.
4. **DSR sample size.** DSR now uses the effective independent count `T × 5/21` instead of counting
   every overlapping observation, which lowers DSR for the same Sharpe.

Items 1, 3 and 4 can only lower Sharpe/DSR. Item 2 changes the return series itself (real return
spreads instead of rank spreads), which can move Sharpe in either direction and makes MaxDD a real,
failable number — so the verdict must be re-measured; the last recorded result (`deployable=False`,
2026-11-15) predates these fixes and must not be cited as current. The ML-registry training path
(`scripts/train_lgbm.py::compute_cpcv_metrics`) has no forward returns in its panel; its DSR/PBO are
scale-invariant and unchanged, and its `cpcv_mean_oos_max_dd` is now `null` rather than a drawdown on
the invented scale. That path still annualizes `mean_oos_sharpe` with the default 252 and counts
overlapping observations as independent — a known, separate follow-up (it feeds `ml/registry.yaml`'s
live `deployable` flag, so it was left out of this validation-only change).

| Metric | Value | Gate |
|---|---|---|
| Sharpe | PENDING | needs > 0.50 |
| PBO | PENDING | < 0.50 |
| DSR | PENDING | needs > 0.95 |
| MaxDD | PENDING | < 30% |
| `deployable` | **False (last recorded, 2026-11-15)** | |

**Re-run:** `python -m scripts.refresh_validations --strategies lgbm_ranker`, then record the result
here and in [`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md) (2026-11-18 entry).

### 2026-11-18 follow-up: the ML-registry CPCV path gets the same horizon treatment — PENDING re-train

`scripts/train_lgbm.py::compute_cpcv_metrics` (the path that writes
`ml/registry.yaml`'s `dsr`/`pbo`/`mean_oos_sharpe` and so its `deployable` flag)
still annualized each 21-day long-short return as if it were one day (Sharpe
overstated by √(252 / (252/21)) = √21 ≈ 4.6×) and counted overlapping
observations as independent. `TrainingPanel` now records its label geometry
(`horizon_days`, and the `step_days` actually used — 5, or 1 after the
full-density fallback), and the CPCV call passes `return_horizon_days`,
`sampling_step_days` and the matching `freq = 252/h`. Its default flattened
panel (one row per (date, ticker), indexed by repeated dates) also counted
every ticker row in DSR's T; `run_cpcv_evaluation` now counts unique index
labels for a flat index (unchanged for every unique-indexed caller). Both
corrections can only lower the registry Sharpe and DSR. The registry row
changes on the next `python scripts/train_lgbm.py` run; until then the stored
`deployable` value was computed the old way.

### 2026-11-30: both CPCV paths purge on the 21-day label end (audit w011) — PENDING re-train / re-run

Each label is a 21-trading-day forward-return rank sampled every 5 trading days, so a training date
up to ~4 sampled dates before a CPCV test block carries test-period returns. Neither gate purged
them: the registry CPCV's default flatten path
(`scripts/train_lgbm.py::compute_cpcv_metrics`, `LGBM_RANKER_NATIVE_MULTIINDEX_CV_ENABLED` off)
and this strategy's validation adapter (`scripts/refresh_validations.py::_build_lgbm_ranker_adapter`)
both handed CPCV `t1=None`, and its synthesized "next row" end purged almost nothing. Now:

- registry: the flatten path purges on the date-level label end (the latest `panel.t1` of any row on
  the date), and so does each fold's inner early-stopping sub-CV; the native path (flag on) already
  did. The flag is kept at its default and only picks the index representation.
- validation: the adapter returns `(strategy_fn, t1)` with `t1` = each outer date + 21 trading days of
  the panel's own price calendar, and the harness threads it into CPCV.

No threshold, model or feature changed and nothing was re-run here. Stricter purging can only make
the gate harder to pass; both verdicts were already `deployable=False`. The numbers above predate
this fix. Re-train with `python scripts/train_lgbm.py` and re-run with
`python -m scripts.refresh_validations --strategies lgbm_ranker --workers 1`, then record both here
and in [`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md) (2026-11-30
audit group F entry). Write-up:
[`docs/known_issues/audit_group_f_ml_leakage_2026_11.md`](../known_issues/audit_group_f_ml_leakage_2026_11.md).

### 2026-12-12 re-run after the w011 purge (closes the 2026-11-30 PENDING re-run)

Sharpe 0.276, DSR 0.748 (11-21, before the fix: 0.408 / 0.842); still `deployable=False`. The
2026-12-08 registry retrain does not feed this number: the adapter retrains a fresh ranker per CPCV
fold. The ML-registry rows are tracked separately. Detail: `docs/VALIDATION_STRATEGY_FIX_LOG.md`,
2026-12-12 entry.

### 2026-12-28: liquidity floor added to the backtest — PENDING re-run

The `lgbm_ranker` backtest now keeps names below the floor out of its long and short books (it still trains on them): a 20-session median of at least $1M traded a day
(`validation/liquidity_floor.py`). The numbers above were measured without it and have not been re-measured.

## Module paper sleeve (`module/lgbm_ranker`)

While the model is not deployable (`ml/registry.yaml`, `deployable: false`) every output is the 0.5 fallback, a missing-input placeholder, so the module has no score rows and its sleeve never trades. Since 2026-11-30 `LGBMRankerSignal.unscored_reason()` says why its last `pre_compute` measured nothing (not deployable / no persisted model / feature build or predict failed / no finite rank) and the sleeve's skip reason carries it ("no scores this cycle: N of N outputs were missing-input placeholders: lgbm_ranker model is not deployable ...").
