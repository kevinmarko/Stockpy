# Signal: `cross_sectional_momentum`

**File:** `signals/cross_sectional_momentum.py`  
**Default weight:** 15.0  
**Score range:** `[-1.0, +1.0]`  
**Regime gate:** Always active  
**Hook pattern:** Two-phase `pre_compute` / `compute`  
**Pilot:** Momentum Leaders (`cross-sectional-momentum`, `pilots/catalog.py`) — backed by a
real, PBO/DSR-gated backtest (`cross_sectional_momentum` in
`scripts/refresh_validations.py`, a 30-name liquid large-cap cross-section).

---

## Rationale

Cross-sectional momentum (XS momentum) ranks assets against each other and bets on
recent winners over recent losers. This is the "classic" momentum anomaly:

> **Reference:** Jegadeesh, N., & Titman, S. (1993). "Returns to Buying Winners and
> Selling Losers: Implications for Stock Market Efficiency." *The Journal of Finance*,
> 48(1), 65–91.

Jegadeesh-Titman (JT) showed that stocks in the top decile of 12-month returns
outperform those in the bottom decile by approximately 1% per month over 3–12 month
holding periods. This is consistently the most replicated finding in empirical asset
pricing.

**XS vs. TSMOM:** The `timeseries_momentum` module asks "is this stock trending up
relative to its own history?" The `cross_sectional_momentum` module asks "is this stock
trending up *compared to its peers in the universe?*" The two signals are positively
correlated but not identical; running both captures independent information.

**Why a 1-month skip?** JT and subsequent literature (including Moskowitz et al. 2012)
find that including the most recent month reverses the momentum signal — short-term
micro-structure noise creates a negative autocorrelation at the 1-month horizon
(Jegadeesh 1990). The skip is implemented in `main_orchestrator.compute_xsec_momentum_ranks()`
using `skip_days=22` and `lookback_days=252`.

---

## Two-Phase Hook

```
pre_compute(universe_df, context):
    1. Compute 12−1M return for each symbol in the universe.
    2. Rank all symbols by return → (rank - 1) / (N - 1) ∈ [0, 1]
       (signals/rank_utils.py::unit_rank, average ranks for ties). N < 2 valid
       returns → no ranks stored (every symbol scores 0).
    3. Store rank in context.xsec_percentile_ranks[symbol].
    (Runs ONCE per cycle — not once per ticker)

compute(row, context):
    rank = context.xsec_percentile_ranks.get(symbol, 0.5)
    score = 2 * (rank - 0.5)    # ∈ [-1, +1]; median rank = 0.0
```

The two-phase pattern is required because cross-sectional ranking needs the full
universe simultaneously. Doing it inside `compute()` (called once per ticker) would
force re-ranking the entire universe N times — both inefficient and potentially
non-deterministic if the universe list is mutable.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| Universe has < 2 tickers with a 12-1M return | No ranks; every ticker scores 0 (neutral). Until 2026-11-18 the rank was `rank(pct=True)`, in [1/N, 1], so a one-ticker universe scored +1.0 (+15 pts) and every universe's mean score was +1/N instead of 0 (+0.25 for the default 4-ticker universe). Now `(rank - 1)/(N - 1)`: lowest 0 → −1, highest 1 → +1, mean exactly 0. The backfill fast path (`ml/forecast_backfill.py`, `unit_rank_rows`) uses the same formula. |
| Universe has 2–3 tickers | Ranks are computed, but have low information content (a 3-stock rank is essentially random). The module should be disabled (`DISABLED_SIGNAL_MODULES`) for very small universes. The code minimum is 2 (a cross-section needs two names); the ≥ 20 in Empirical Notes is a literature guideline, not enforced. |
| `XSec_12_1M` column missing (< 253 bars) | Symbol's rank defaults to 0.5 (median) → score = 0.0. The module does not fabricate a rank. |
| All tickers in universe show the same return | All ranks = 0.5 → all scores = 0.0. Correct behaviour. |
| New symbol enters universe | First cycle will have rank from its available history; if < 253 bars, defaults to 0.5. Second cycle onward uses full 12-month window. |
| Microcap ticker with wide bid-ask spread | The return computation uses closing prices (not mid-prices), which may embed a stale-price bias for illiquid names. The multifactor module excludes microcaps from cross-sectional z-scoring; XS momentum does not, so use with caution for sub-$300M market cap names. |
| Live Robinhood queue (`engine/advisory.py` → `StrategyEngine.evaluate_security`) | Fixed 2026-11-17 (scoring-parity Phase 1, reason C): the per-symbol row had `ticker` but no `Symbol`, so `compute()` looked up `""` and scored 0 on every live-queue symbol although the ranks were in `context_extras`. The row now carries `Symbol` and every pre-computed `SignalContext` field is copied from `context_extras`. The StrategyEvalStep per-ticker fallback still passes no context (its own fix). See [`docs/known_issues/scoring_path_divergence_live_queue_2026_11.md`](../known_issues/scoring_path_divergence_live_queue_2026_11.md). |

---

## Config Requirements

The `config.COLUMN_SCHEMA` must include:

```python
{"header": "XSec 12-1M Return", "key": "XSec_12_1M", "format": "percent"},
{"header": "XSec Momentum Rank", "key": "XSec_Momentum_Rank", "format": "percent"},
```

These are written by `main_orchestrator.py` after `run_pre_compute()` is called.

---

## Empirical Notes

- JT (1993) documented the anomaly in US equities 1965–1989; it has replicated across
  international markets, asset classes (commodities, bonds, FX), and time periods
  through at least 2020.
- **Momentum crashes**: the anomaly has two well-documented crash episodes — April 2009
  (momentum stocks were heavily short from the bear market) and July–August 2020
  (growth-to-value rotation). In both cases, the `macro_regime` module was in RISK ON,
  meaning the crash was genuinely hard to predict from macro data alone.
- **Minimum universe size for meaningful signal**: the academic literature suggests ≥ 20
  stocks for XS momentum to be statistically meaningful. The default universe of 4 tickers
  (AAPL, MSFT, JNJ, AGNC) is below this threshold; XS momentum with this universe should
  be treated as a tiebreaker, not a primary driver. Expand the universe via `WATCHLIST`
  or `watchlist.txt` for better cross-sectional signal.

---

## Composite ablation (`signal_replay_weighting_ablate_xsec*`, 2026-11-21)

This module's weight inside the live composite is under a 20-year point-in-time ablation test, run because it carries the live entry-score inversion ([`score_rewards_extension_2026_11.md`](../known_issues/score_rewards_extension_2026_11.md), "20-year module-ablation replay"). The standalone gate below tests the module's own rule, not its weighted contribution to the composite. **Result** (5,003 days, 2007–2026, coverage 100%): removing this module makes the composite significantly worse: −0.84%/yr net, 95% CI [−1.62%, −0.04%]; halving it is −0.35%/yr, CI [−0.88%, +0.20%]. The weight stays. Full table: `docs/VALIDATION_STRATEGY_FIX_LOG.md`.

## Backtest Validation (`cross_sectional_momentum`, 2026-07 / 2026-08)

The `STRATEGY_REGISTRY` proxy for this module — `cross_sectional_momentum` — originally
failed the MaxDD gate at 37.9% (>30%). Fixed 2026-07 by adding `SPY` as a
benchmark-only trend-filter input, mirroring `relative_strength_xsec`'s pre-existing
pattern.

| Metric | Before (2026-07) | After (2026-07) | Gate |
|---|---|---|---|
| Sharpe | 0.848 | 0.872 | > 0.50 ✅ |
| PBO | 0.067 | 0.156 | < 0.50 ✅ |
| DSR | 1.000 (shortcut) | 1.000 (shortcut) | > 0.95 ✅ |
| MaxDD | 37.9% | **20.2%** | < 30% ✅ (was FAIL) |
| `deployable` | False | **True** | |

See [PR #311](https://github.com/kevinmarko/Stockpy/pull/311) and
[`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md) for the
full 12-strategy series this fix was part of.

### 2026-08 addendum: `VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED` re-validation

`cross_sectional_momentum` is a single-variant adapter (`n_trials=1`), so the `DSR =
1.000` above is the legacy shortcut value (`deflated_sharpe_ratio` never ran its real
computation for `n_trials<=1`), not a genuinely computed result. Re-run under
`settings.VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED=True` (same
2005-01-01–2024-12-31 window, real network-backed data) to close the gap left when
that flag was enabled operator-side on 2026-08-14 with no follow-up validation:

| Metric | Before (flag off) | After (flag on) | Gate |
|---|---|---|---|
| Sharpe | 0.872 | 0.872 | > 0.50 ✅ (unchanged) |
| PBO | 0.156 | 0.156 | < 0.50 ✅ (unchanged) |
| DSR | 1.000 (shortcut) | **0.999961** (real) | > 0.95 ✅ |
| MaxDD | 20.2% | 20.2% | < 30% ✅ (unchanged) |
| `deployable` | True | **True** (unchanged) | |

A forward check through 2026-08-01 (~19 months more live data) gives DSR=0.9999925,
the same conclusion. See
[`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md)'s
2026-08-17 entry for the full 5-strategy re-validation and methodology.


### 2026-08-18 Full Validation Run (`cross_sectional_momentum`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 0.9478 |
| **PBO** | 0.1333 |
| **DSR** | 1.0000 |
| **Max Drawdown** | 14.43% |
| **Deployable** | ✅ True |

### 2026-08-21 addendum: tiered universe widening (real S&P 500 roster)

`STRATEGY_REGISTRY["cross_sectional_momentum"]`'s universe changed from a hardcoded
30-name list (`_XSEC_UNIVERSE_30`, plus SPY as benchmark — 31 total) to the real,
current S&P 500 constituent roster sourced live from `universe_engine.get_sp500_constituents()`
(`_XSEC_UNIVERSE_WIDE`, plus SPY — 504 total), via a new `scripts/refresh_validations.py::
_load_wide_universe()` loader. `cross_sectional_momentum`'s per-ticker computation
collapses into date-indexed columns before CPCV ever sees the data, so this adapter's
CPCV cost is `O(dates)` regardless of ticker count — the widened universe was free to
apply here.

| Metric | Before (30-name list) | After (504-name real roster) | Gate |
|---|---|---|---|
| Sharpe | 0.675 | **0.995** | > 0.50 ✅ |
| PBO | 0.000 | 0.492 | < 0.50 ✅ (narrow margin — see note) |
| DSR | 0.999 | 1.000 | > 0.95 ✅ |
| MaxDD | 29.3% | **25.0%** | < 30% ✅ |
| `deployable` | True | **True** (unchanged) | |

`PBO` moved from 0.000 to 0.492 in the same run that `n_trials` moved from 1 to 2 (the
wider universe changed which variants the adapter's own trial-count bookkeeping sees) —
still under the `< 0.50` gate, but close enough to be worth watching on a future re-run
rather than treated as settled. The "before" row above is one of four
`cross_sectional_momentum`/`relative_strength_xsec`/`multifactor_lowvol_size`/
`signal_replay_balanced_blend` rows that reported near-identical Sharpe/PBO/DSR/MaxDD to
5-6 significant figures in the baseline capture for this change — flagged as a possible
harness-invocation bug in `docs/VALIDATION_STRATEGY_FIX_LOG.md`'s 2026-08-21 entry,
unresolved as of this writing; read the "before" column with that caveat.

**Scope, honestly stated**: this widens BREADTH, not point-in-time survivorship-bias
correction — `universe_engine.get_sp500_constituents()` currently returns the same
current ~503-name roster for every historical date (Wikipedia's historical-changes table
was removed in 2026-08 and the FMP fallback needs an unconfigured API key in this
environment). See `docs/VALIDATION_STRATEGY_FIX_LOG.md`'s 2026-08-21 entry for the full
before/after table across all 7 affected strategies and the complete scope statement.

### 2026-08-22 addendum: universe-coverage fail-closed gate — this strategy's own prior "after" numbers were unverified-coverage

The 2026-08-21 "after" row above (Sharpe 0.995, PBO 0.492, DSR 1.000, MaxDD 25.0%,
`deployable=True`) was recorded with **no measurement of how much of the 504-name
declared universe was actually fetched that run**. A follow-up audit found this
strategy's `deployable` verdict swinging wildly (PBO 0.11→0.69, Sharpe 0.68→1.01) across
dozens of runs recorded in the durable `validation_runs` DB table with no code changes in
between — empirically root-caused to *other* concurrent validation runs on this shared
machine hitting FMP's rate-limit cooldown at different points, each ending up with a
differently-incomplete universe (see `docs/known_issues/xsec_universe_coverage_concurrency_variance.md`
for the full investigation, including the 3x bit-identical reruns that proved the
strategy logic itself is deterministic). `validation/harness.py` now tracks
`universe_coverage`/`universe_coverage_ok` and forces `deployable=False` below 90%
coverage regardless of the other four gates — see
`docs/VALIDATION_STRATEGY_FIX_LOG.md`'s 2026-08-22 entry for the fix and the
fail-closed-by-design decision.

**Coverage-verified re-run** (`--strategies cross_sectional_momentum,sector_quality_rank
--start 2005-01-01 --n-cpcv-splits 15 --n-test-splits 4 --workers 1 --json`, this
worktree's fixed code):

| Metric | 2026-08-21 (unverified coverage) | 2026-08-22 (coverage-verified) | Gate |
|---|---|---|---|
| Sharpe | 0.995 | 1.005 | > 0.50 ✅ |
| PBO | 0.492 | **0.592** | < 0.50 ❌ **FAIL** |
| DSR | 1.000 | 1.000 | > 0.95 ✅ |
| MaxDD | 25.0% | 18.8% | < 30% ✅ |
| Universe coverage | not tracked | **504/504 (100%)** | >= 90% ✅ |
| `deployable` | True | **False** | |

**A real, measured reversal, not noise.** The 2026-08-21 entry already flagged PBO=0.492
as "close to the gate... worth watching on a future re-run" — that watch condition
resolved to a genuine failure: this coverage-verified re-run's PBO is 0.592, over the
`< 0.50` threshold. Sharpe/DSR/MaxDD are all similar to the prior run; PBO alone moved
enough to flip `deployable` to `False`. No root cause is asserted for the exact PBO delta
beyond the observation itself. **This strategy's current, correct status is
`deployable=False`** — the 2026-08-21 "after" row above should be read as unverified-
coverage (real, not fabricated, but with no coverage measurement backing it), superseded
by this addendum. Full write-up: `docs/VALIDATION_STRATEGY_FIX_LOG.md`'s 2026-08-22 entry.


### 2026-11-15 re-run: `cross_sectional_momentum` is now `deployable=False`

Monthly refresh was overdue (last reports 2026-09-26), so `python -m scripts.refresh_validations --workers 4` was re-run against real FMP data for all 20 registered strategies (universe coverage 100% for every one, so this is not the concurrent-throttling artefact documented in `docs/VALIDATION_STRATEGY_FIX_LOG.md`). No threshold, filter or parameter was changed; this is a measured outcome of extending the sample to 2026-11-13.

| Metric | 2026-09-26 | 2026-11-15 | Gate |
|---|---|---|---|
| Sharpe | 1.000 | 0.986 | > 0.50 ✅ |
| PBO | 0.356 | **0.867** | < 0.50 ❌ |
| DSR | 1.000 | 1.000 | > 0.95 ✅ |
| MaxDD | 16.7% | 16.4% | < 30% ✅ |
| `deployable` | True | **False** | |

Source for the 2026-09-26 column: `reports/history/cross_sectional_momentum_validation_history.jsonl`, 2026-09-26 row (measured: PBO 0.3556, DSR 0.99999559, Sharpe 1.00008, MaxDD 0.16732).

The only failing gate is PBO, which moved from 0.356 (2026-09-26, passing) to 0.867 (2026-11-15) while Sharpe (1.000 → 0.986), DSR (1.000 on both) and MaxDD (16.7% → 16.4%) barely moved. In the run history the PBO read 0.533 (2026-09-14), 0.378 (2026-09-21), 0.356 (2026-09-26) and then 0.867 (2026-11-15). This strategy's PBO has swung between runs before (see the 2026-08-22 entries in `docs/VALIDATION_STRATEGY_FIX_LOG.md`, which traced that to concurrent FMP throttling). This run had 100% universe coverage and no concurrent validation run, so the swing is not that artefact; the PBO is measured, with `n_trials=2`. Reported honestly as `deployable=False`.


### 2026-12-28: liquidity floor added to the backtest (FAIL to PASS, borderline)

The book now holds a name only above a $1M median dollar volume (`validation/liquidity_floor.py`). On the same data:
Sharpe 0.940 → 0.931, DSR 1.000 → 1.000, PBO 0.533 → **0.467**, MaxDD 15.5% → 15.5%. The pass is PBO moving under 0.50
on 3 of 45 test paths with two variants, not a better strategy.

**Stored re-run the same day (live Mac, window ends 2026-12-24): FAIL.** Sharpe 0.931, DSR 1.000, PBO **0.556**,
MaxDD 15.5%. This is the stored verdict; the borderline pass above did not hold.

## Backfill-Screen Live Meta-Labeler Bridge

This signal is eligible for the `ml/forecast_backfill.py` meta-labeler bridge.
- **Registry Key**: `meta_labeler_backfill_cross_sectional_momentum`
- **Live Horizon**: 10 days (default)
- **Measured DSR/PBO**: Pending a successful run (requires explicit opt-in).
- **Feature-Compatibility Caveat**: RESOLVED — the live per-ticker row (`strategy_engine.py::evaluate_security()`) was widened with the 9 previously-missing feature names this signal (and its 5 siblings) declare, genuinely computed in `processing_engine.py`/`ml/forecast_backfill.py`, not merely whitelisted. `check_feature_compatibility()` now returns `True` for this signal's real `meta_label_features` (see `tests/test_train_meta_labelers.py::TestSixEligibleSignalsFeatureCompatibility`). A trained model for this signal can now actually reach `global_meta_registry` once it separately clears the DSR/PBO deployability gate (unchanged by this fix). **Correction: the "Signal column unconditionally NaN" gap this section previously described is stale and no longer accurate.** `step_3_generate_primary_signals` now detects this module's overridden `pre_compute` and routes it through `_run_cross_sectional_module`'s real two-phase replay (via `compute_batch_xsec`'s vectorized fast path) — verified directly: a synthetic-panel run trains all 4 horizons with a genuinely two-sided (+1/-1) Signal column. The dangling "KNOWN GAP docstring" this section referenced was itself removed from `ml/forecast_backfill.py` by an earlier fix; do not treat that docstring as still describing current behavior.
- **Same formulas as live (2026-12)**: the backfill trainer now computes `RSI_14`/`RSI_2` with the live Wilder RSI, and `GARCH_Vol` is no longer a feature (its training value was an EWMA, the live one a GJR-GARCH fit). Price levels and `Vol_Ratio` are no longer features either (later splits leak into them; volume is partial intraday). A backfill model trained before this is refused until retrained, and a bet with a missing feature gets no probability (new entry sized at 0). See `docs/architecture/ml-and-reports.md`.
