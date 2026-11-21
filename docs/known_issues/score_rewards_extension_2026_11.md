# Entry score rewards extension: which signal modules drive the inversion (2026-11)

**Status: diagnosed 2026-11-21; a 20-year ablation replay (same day) keeps both modules. No weight change.** The inversion comes mostly from two signal
modules, `cross_sectional_momentum` and `relative_strength`. The data does not support a new
extension-aware penalty: in-sample, simply turning the two modules off does at least as well as
every penalty variant tried, and the operator can already do that with
`settings.DISABLED_SIGNAL_MODULES`. `cross_sectional_momentum` has failed its own deployability
gate since the 2026-11-15 refresh (PBO 0.867) but still carries weight 15 in the live score.
`relative_strength_xsec` passes the gate over 20 years. What to do is the operator's call (see
"Options" below). Follows root cause 2 of
[`paper_pipeline_losses_regime_flip_entries_2026_11.md`](paper_pipeline_losses_regime_flip_entries_2026_11.md).

## Symptom

`python scripts/feature_freeze_status.py` at 2026-11-21: 26 counted closed `main_pipeline` trades,
38% win rate, realized −$2,684. Across the 23 trades with an entry snapshot (closed and open), the
correlation of the trade's result with its entry `signal_score` is **−0.73**. The 7 entries scored
≥ 90 averaged **−15.9%**; the 16 below 90 averaged −2.0%. The result also falls with the 20-day
run-up before entry (−0.56, n=31) and the 60-day run-up (−0.64, n=31).

## Data and method

All reads were read-only (the store's `PaperAccountStore(readonly=True)` engine, via `db_config`,
and SQLite `mode=ro` for `price_bars`). Nothing was written.

- **Trades (n=23).** Every counted `main_pipeline` trade: 26 closed plus 5 open, 31 in all. 23 of
  them have a `paper_entry_snapshots` row whose `key_indicators_json.score_components` holds each
  signal module's weighted contribution (`module score × SIGNAL_WEIGHTS`, so `50 + Σ components`
  is the raw score before the 0–100 clamp); the other 8 predate the snapshots. Result = realized
  return (closed) or latest stored close vs entry (open), as in `feature_freeze_status.py`. Run-up
  = 20/60-trading-day return from `price_bars` closes strictly before the entry date.
- **Scored universe (independent of what was traded).** One `OUTPUT_DIR/history/state_snapshot_*.json`
  per day, 2026-09-22 to 2026-11-12 (38 days, 97 symbols, 1,484 symbol-days for a 5-day horizon).
  For each symbol-day: the logged `score_components`, the 20-day run-up from closes up to the
  snapshot date, and the forward return from the first close **after** the snapshot date to H
  trading days later (H = 5, 10, 20; median hold of the counted trades is 10 calendar days, about
  7 trading days). Statistic: the daily Spearman rank correlation (IC) between a contribution and
  the forward return across that day's symbols (days with fewer than 8 symbols skipped), averaged
  over days, with the share of days it was positive. The "BUY subset" keeps only rows whose
  `action` was BUY or STRONG BUY, the names that actually compete for an entry.

## Findings

### 1. In the traded sample, the momentum modules carry the inversion

Contribution of each module vs the trade's result, n=23 (2026-10-09: 15 entries, 2026-11-02: 8).
"Within-date" removes each entry day's mean from both sides, so the shared market move of a batch
does not count.

| Module (weight) | Nonzero in | Pearson r vs result | Spearman | Within-date r (p) | r vs 20d run-up | r vs 60d run-up |
|---|---|---|---|---|---|---|
| `cross_sectional_momentum` (15) | 22 / 23 | **−0.69** | −0.75 | **−0.62** (0.002) | +0.42 | +0.43 |
| `relative_strength` (10) | 23 / 23 | **−0.58** | −0.64 | **−0.52** (0.011) | +0.41 | +0.25 |
| `aroon_trend` (15) | 23 / 23 | −0.46 | −0.41 | −0.58 (0.004) | +0.66 | +0.38 |
| `sortino_drawdown` | 12 / 23 | −0.38 | −0.43 | −0.24 (0.27) | +0.28 | +0.42 |
| `timeseries_momentum` (15) | 23 / 23 | −0.35 | −0.47 | −0.24 (0.26) | +0.16 | +0.26 |
| `forecast_alignment` | 23 / 23 | −0.35 | −0.45 | −0.20 (0.36) | +0.09 | +0.26 |
| `edge_garch` | 7 / 23 | +0.38 | +0.40 | +0.38 (0.07) | −0.35 | +0.02 |
| `rsi_extremes` | 2 / 23 | +0.45 | +0.47 | +0.37 (0.08) | −0.56 | −0.52 |
| `macd_momentum`, `graham_value`, `dividend_quality`, `multifactor` | — | −0.10 to +0.33 | | −0.10 to +0.13 | | |
| Sum of the four momentum modules | | | | **−0.77** (< 0.001) | | |

`macro_regime` was +10 on every trade (no variation); `lgbm_ranker`, `news_catalyst`,
`regime_multiplier` and `sector_quality_rank` were 0 on every trade.

A within-date permutation test (5,000 shuffles of results inside each entry day) gives one-sided
p < 0.001 for `cross_sectional_momentum`, 0.004 for `relative_strength` and 0.002 for `aroon_trend`.
**These p-values overstate the evidence.** They treat the 23 trades as independent, but the
2026-10-09 batch holds six semiconductor names (LITE, AMAT, ASML, TSM, SITM, AMD) that fell
together, and those are the names the momentum modules scored highest. The within-day pattern is
mostly one sector move on one day.

The score also saturates: 5 of the 7 entries scored ≥ 90 sit at the clamp of exactly 100 with
raw scores of 105–127 (TSM 125.9, XOM 126.1, SHEL 126.6, ASML 105.9, MPC 105.3), so the top of the
scale cannot rank those names against each other.

### 2. In the scored universe, the inversion is confined to `cross_sectional_momentum` and `relative_strength` among BUY candidates

Mean daily rank IC vs forward return (share of days positive):

| | All scored rows, 5d | All, 10d | All, 20d | BUY subset, 5d | BUY subset, 10d |
|---|---|---|---|---|---|
| Days | 32–38 | 29–35 | 19–25 | 23–24 | 22–23 |
| `score` | +0.03 (44%) | −0.00 (52%) | −0.11 (32%) | −0.02 (48%) | −0.05 (36%) |
| 20d run-up before the date | +0.05 (66%) | +0.06 (69%) | −0.02 (52%) | −0.12 (38%) | **−0.23 (13%)** |
| `cross_sectional_momentum` | −0.00 (47%) | −0.04 (45%) | −0.15 (29%) | **−0.20 (17%)** | **−0.32 (22%)** |
| `relative_strength` | −0.02 (47%) | −0.08 (45%) | −0.16 (29%) | −0.09 (33%) | −0.17 (22%) |
| `aroon_trend` | −0.01 (46%) | +0.03 (50%) | −0.06 (38%) | −0.02 (42%) | −0.03 (35%) |
| `timeseries_momentum` | +0.09 (53%) | +0.07 (55%) | −0.01 (52%) | +0.08 (58%) | +0.11 (70%) |
| Score without the four momentum modules | +0.09 (59%) | +0.09 (69%) | +0.01 (53%) | +0.09 (57%) | +0.19 (64%) |

Rows: 1,484 (all, 5d), 1,269 (all, 10d), 830 (all, 20d), 438 (BUY, 5d), 382 (BUY, 10d).

- Across **all** scored names there is no inversion at the holding horizon: the score's IC is
  about zero at 5 and 10 days, and a bigger 20-day run-up slightly *helped* (+0.05/+0.06).
- Among **BUY candidates**, `cross_sectional_momentum`'s contribution ranked forward returns the
  wrong way on 78–83% of days, and the 20-day run-up did too at 10 days (87% of days). This is the
  same pattern as the trades, seen on 52–58 symbols rather than 23 trades.
- `aroon_trend`'s negative within-trade reading does **not** carry over to the universe (IC ≈ 0),
  so it is not a culprit outside the two traded batches. `timeseries_momentum` is positive.
- The BUY rows scored ≥ 90 did not do worse than the rest over the same window: −1.2% vs −1.9%
  at 5 days, −3.1% vs −3.1% at 10 days, −7.7% vs −6.9% at 20 days. The paper book's ≥ 90 gap
  (−15.9% vs −2.0%) is mostly the two entry days it happened to trade.

How much these numbers are worth: 22–24 trading days of one regime (late September to mid November
2026). The daily ICs overlap (a 10-day forward window spans 10 daily rows), so the number of
independent observations is far smaller than the day count. No significance was computed for the
universe ICs and none is claimed.

### 3. A penalty for extension does not beat turning the two modules off

Recomposing each score as `clamp(50 + Σ components, 0, 100)` with the two modules changed. On the
BUY subset the table gives the mean daily IC (share of days positive) and the top-scored fifth's
forward return minus that day's mean:

| Variant | BUY subset, 5d | BUY subset, 10d | Trades (n=23): Pearson / ≥ 90 mean |
|---|---|---|---|
| As logged | −0.035 (46%), −0.34% | −0.051 (30%), −0.96% | −0.72 / −15.9% (n=7) |
| `cross_sectional_momentum` off only | +0.044 (58%), +0.22% | +0.057 (57%), +0.05% | −0.54 / −13.9% (n=5) |
| Both modules off | +0.099 (62%), +0.76% | +0.136 (61%), +1.47% | −0.20 / −8.0% (n=5) |
| Positive contribution zeroed when 20d run-up > 5% | +0.098 (58%), +0.60% | +0.134 (65%), +1.52% | −0.33 / −12.0% (n=4) |
| … > 10% | +0.099 (71%), +0.11% | +0.120 (70%), +0.49% | −0.38 / −12.0% (n=4) |
| … > 15% | +0.029 (67%), +0.22% | +0.039 (61%), +0.23% | −0.61 / −15.0% (n=6) |

Three thresholds were tried on the same data that produced the finding, so every row is in-sample.
Even so, the run-up conditioned penalty never clearly beats removing both modules. What hurts
here is the modules' signal in this window, not their reading on extended names in particular.
That is why no extension penalty was built: it would add a flag and a threshold fit to 2 months of
data without beating a control that already exists.

### 4. Long-run validation: the two modules disagree

From the latest monthly refresh (2026-11-15, `reports/history/*_validation_history.jsonl`, 100%
universe coverage, backtests from 2005/2006 to 2026-11-13; `docs/VALIDATION_STRATEGY_FIX_LOG.md`,
2026-11-15 entry):

| Strategy | Sharpe | PBO | DSR | MaxDD | Deployable |
|---|---|---|---|---|---|
| `cross_sectional_momentum` | 0.986 | **0.867** | 1.000 | 16.4% | **False** (PBO ≥ 0.50; was True with PBO 0.356 on 2026-09-26) |
| `relative_strength_xsec` | 0.917 | 0.000 | 1.000 | 15.8% | True |

- **`cross_sectional_momentum` currently fails its own deployability gate**, yet it still feeds
  the live composite at weight 15. That module is also the strongest culprit in both the trades and
  the BUY-candidate universe. A failed gate does not by itself remove a module from the composite:
  that only happens through `DISABLED_SIGNAL_MODULES`.
- **`relative_strength_xsec` passes** over 20 years. Its inversion here (weaker than
  `cross_sectional_momentum`'s in the universe) could be a momentum crash or a regime effect (a sharp
  reversal in semiconductors and energy) rather than a broken signal. Nothing measured here can
  tell those two explanations apart.

The registry strategies are standalone backtests of each signal's rule, not of its weighted
contribution inside the composite, so neither verdict measures the composite directly.

## What is not the cause

- **Score arithmetic.** For all 23 trades, `50 + Σ score_components` reproduces `signal_score` to
  within 0.5 (the score is rounded to an integer) or hits the 100 clamp; there is no hidden term.
- **Lookahead in the run-up.** `ROC_20` is `Close.shift(1) / Close.shift(21) − 1`
  (`processing_engine.py`), and the run-ups in this analysis use closes strictly before the entry
  or snapshot date.

## Visibility added (2026-11-21)

Nothing used to tell the operator that a module with live weight is non-deployable. The preflight
now has a `live_weight_deployability` WARN (and `state_snapshot.json` a `live_weight_deployability`
key) listing every live-weighted module that is `failed`, `unknown` or `never_validated`, with
weight, PBO/DSR/Sharpe/MaxDD and run date (`shared/live_weight_deployability.py`). Observability
only: no weight changed, no module disabled. On the 2026-11-15..19 reports it flags 8 of 17
live-weighted modules: `failed` = `rsi_extremes` (DSR 0.929, Sharpe 0.42), `cross_sectional_momentum`
(PBO 0.867), `graham_value` (Sharpe 0.49), `forecast_alignment` (DSR 0.598, Sharpe 0.11),
`lgbm_ranker` (weight 0.1); `never_validated` = `macd_momentum`, `aroon_trend` (only validated inside
the `macd-trend` blend), `news_catalyst`. So `cross_sectional_momentum` is not the only one.

## Options (the operator's call; none are enabled)

1. **Do nothing yet** and re-run this analysis when the freeze reaches 30–50 closed trades from
   more than two entry days. The universe check does not depend on trades: it can be re-run
   whenever more daily snapshots exist.
2. **Turn `cross_sectional_momentum` off** with the existing `DISABLED_SIGNAL_MODULES`
   (`["cross_sectional_momentum"]`). It is the strongest culprit in both samples and currently
   fails its own gate, so this case does not rest on the 2-month window alone. On its own it
   removes part of the in-sample inversion (section 3), less than turning both off. Adding
   `relative_strength` too gives the in-sample "both off" row above, but goes against that module's
   passing 20-year validation. Either way this changes trading behavior through an existing control,
   so measure it forward on the paper ledger rather than trusting the in-sample gain above.
3. **Rely on the entry filters already built**, all default off: `PAPER_PIPELINE_MAX_RUNUP_20D`
   withholds an extended BUY (its replay variants V0X/V3RX are pending), and the daily entry cap
   ranks by Kelly Target, not score (`docs/RUNBOOK.md` §3.19).
4. **Validate a regime-conditioned momentum weight** (for example a smaller weight for the two
   modules while the HMM is not risk-on) through `validation/harness.py` before any code reaches the
   live scorer. This is new work and needs a plan and the operator's OK under the freeze.

**Follow-up (2026-11-21): dynamic signal weights.** `signals/dynamic_weights.py` now computes a
per-module multiplier every cycle from each module's gate verdict and live cross-sectional IC, and
records it in `state_snapshot.json` → `dynamic_signal_weights`. It ships in `shadow` mode, so no score
changes until the operator sets `DYNAMIC_SIGNAL_WEIGHTS_MODE=on`. On 2026-11-21's data the shadow
decision's raw (pre-smoothing) multipliers halve the failed-gate modules (`cross_sectional_momentum`, `rsi_extremes`, `graham_value`,
`forecast_alignment`, `lgbm_ranker`) and sets `macd_momentum`/`aroon_trend` to 0.625 (failed blend
proxy) and `news_catalyst` to 0.75. It leaves `relative_strength` at 1.0, because its own validation
passes and its live IC is still immature. The smoothed multiplier starts from 1.0 and moves 30% of
the way toward the raw value each trading day. How it works and its scope limits:
`docs/signals/README.md` ("Dynamic signal weighting"). Flip and rollback: `docs/RUNBOOK.md` §3.20.

## Follow-up: 20-year module-ablation replay (2026-11-21): keep both modules

The case for removing `cross_sectional_momentum` above rests on 2 months and 2 entry days. Before
any live weight changes, the composite is tested point in time with the module removed. Three
trials were added to the dynamic-weight replay (`scripts/refresh_validations.py`,
`WEIGHTING_ABLATION_TRIALS`), pre-registered with no sweep:

| Registry id | Change vs static weights |
|---|---|
| `signal_replay_weighting_ablate_xsec` | `cross_sectional_momentum` weight 0 |
| `signal_replay_weighting_ablate_xsec_rs` | `cross_sectional_momentum` and `relative_strength` weight 0 |
| `signal_replay_weighting_half_xsec` | `cross_sectional_momentum` weight × 0.5 |

Each recombines the same per-module raw-score panel as `signal_replay_weighting_static` and trades
the same top-half SPY-SMA200 book. The criterion is the paired block-bootstrap 95% CI on the daily
net return difference (trial − static), in `weighting_diagnostics.json` → `ablation`. Each trial also
gets its own gate.

**Decision rule, fixed before the run.** Recommend removing or halving a module only if its trial's
CI lies entirely above zero, or its lower bound is above −0.2%/yr while the trial passes its own
gate, and the in-sample evidence above points the same way. Otherwise the inversion reads as a
2-month regime effect, and the weights stay. Either way the live change goes through
`DISABLED_SIGNAL_MODULES` / `SIGNAL_WEIGHTS` in the runtime-flags store or `.env`, both already set
on the operator's machine. Since those scores also feed the Robinhood queue, the change is the
operator's call.

Command (needs `FMP_API_KEY`, about an hour, run alone):

```
python -m scripts.refresh_validations --strategies signal_replay_weighting_family,signal_replay_weighting_static,signal_replay_weighting_ablate_xsec,signal_replay_weighting_ablate_xsec_rs,signal_replay_weighting_half_xsec --start 2005-01-01 --workers 1 --json
```

**Result.** Run on 2026-11-21, 16:55–17:10 ET, on the operator's machine with real FMP bars. Coverage 100% on every entry; n = 5,003 days, 2007-01-04..2026-11-20; 100 names. It is the first run on the precomputed-IC schedule (#1271). It took 15 minutes, against more than an hour for the weighting entries before. `static` and `dynamic_ic` reproduce run 2 exactly (Sharpe 0.863 / 0.864; dynamic − static +0.06%/yr, CI [−0.41%, +0.54%]), which is the end-to-end check of that rewrite.

| Trial (vs static) | Mean diff, net, /yr | 95% CI, /yr | Sharpe (net) | MaxDD | Own gate |
|---|---|---|---|---|---|
| `ablate_xsec` (`cross_sectional_momentum` 0) | −0.84% | [−1.62%, −0.04%] | 0.839 | 16.4% | pass |
| `ablate_xsec_rs` (+ `relative_strength` 0) | −1.16% | [−2.30%, −0.07%] | 0.860 | 15.8% | pass |
| `half_xsec` (`cross_sectional_momentum` × 0.5) | −0.35% | [−0.88%, +0.20%] | 0.860 | 16.0% | pass |
| static (reference) | — | — | 0.863 | 15.9% | pass |

By the rule above, **neither module is removed or halved**. Over 20 years, point in time, the composite does significantly *better* with `cross_sectional_momentum`, and better still with `relative_strength` as well. The 2-month inversion in the trades and BUY candidates above is therefore best read as a regime effect: a momentum reversal in semiconductors and energy. It does not show a broken signal.

What still limits the damage is the entry and exit discipline that has shipped on since #1249:
- the daily entry cap;
- the sector cap;
- the 2.5× ATR stop;
- the 20-day run-up filter. On the operator's machine `.env` sets it to 0, which turns it off.

Re-run this analysis when the freeze reaches 50 closed trades from more than a handful of entry days.

## How to reproduce

- Trades: `PaperAccountStore(readonly=True).get_full_closed_trades()` through
  `scripts/feature_freeze_status.py::pipeline_owned`, plus `_read_open_pipeline_rows`; join
  `entry_snapshot_id` to `paper_entry_snapshots.key_indicators_json` → `score_components`; run-ups
  from `_read_pre_entry_runups`.
- Universe: the last `state_snapshot_*.json` of each UTC day in `OUTPUT_DIR/history/`,
  `signals[].score_components`, `signals[].action`, `signals[].score`, with forward returns from
  `price_bars` closes after the snapshot date.
- Statistics: per-date Spearman IC (≥ 8 symbols per day), date-demeaned Pearson for the trades,
  within-date permutation (5,000 shuffles, seed 0).

## Follow-up: `Score_Uncapped` measurement (2026-11-21)

Five of the seven ≥ 90 entries sat exactly on the 100 cap, so the snapshot, dashboard and queue could not tell them
apart. The clamp is `max(0.0, min(100.0, score))` in `signals/aggregator.py::SignalAggregator.aggregate()`
(and `.clip(0, 100)` in `aggregate_vectorized()`); `strategy_engine.py::evaluate_security()` then rounds it to the
int `Score`. No uncapped value was kept anywhere except implicitly in `Score_Components` (`50 + Σ components`).

`evaluate_security()` now also returns **`Score_Uncapped`** (float): `50 + Σ finite module contributions`, i.e. before
the 0–100 clamp; NaN when no module contribution is measurable or when the coverage floor applied (the row is "HOLD (insufficient data)", so there is no uncapped decision score) (never the capped
score or a bare 50). It is threaded into `dashboard_df` (`pipeline/production_steps.py`, default None → NaN) and into
the paper entry snapshot's `key_indicators_json` as `score_uncapped` (null when NaN; `CONTEXT_SCHEMA_VERSION`
unchanged). It is deliberately **not** added to `state_snapshot.json` (either writer), so parity is untouched.
Nothing reads it: `Score`, `Action Signal`, ranking, sizing and caps are unchanged. Tests:
`tests/test_score_uncapped_measurement.py`.
