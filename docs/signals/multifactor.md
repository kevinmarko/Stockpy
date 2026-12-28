# Signal: `multifactor`

**File:** `signals/multifactor.py`  
**Default weight:** 15.0  
**Score range:** `[-1.0, +1.0]`  
**Regime gate:** Always active  
**Hook pattern:** Two-phase `pre_compute` / `compute`  
**Microcap exclusion threshold:** $300M (configurable via `MULTIFACTOR_MICROCAP_THRESHOLD`)  
**Pilot:** Multifactor (`multifactor`, `pilots/catalog.py`) — backed by a real,
PBO/DSR-gated backtest (`multifactor_lowvol_size` in `scripts/refresh_validations.py`),
but the backtest validates only the Low-Vol + Size sleeve; Value/Quality need
point-in-time fundamentals no free vendor supplies, so the headline Sharpe reflects the
honest, narrower proxy — not the full 4-factor blend.

---

## Rationale

This module implements a composite of four Fama-French factors adapted for the
long-only advisory context:

> **Primary reference:** Hou, K., Xue, C., & Zhang, L. (2020). "Replicating Anomalies."
> *The Review of Financial Studies*, 33(5), 2019–2133.

The four factors and their priors:

| Factor | Variable | Prior (Hou-Xue-Zhang) |
|--------|----------|----------------------|
| **Value** | Book-to-market + earnings yield | High value → higher returns |
| **Quality** | Mean of available {ROE, operating margin, gross margin} | High quality → higher returns (Asness, Frazzini & Pedersen 2019) |
| **Low Volatility** | −realized vol (60-day) | Low vol → higher risk-adjusted returns (Frazzini & Pedersen 2014) |
| **Size** | −log(market cap) | Smaller → higher expected returns (Fama & French 1993) |

Note: **momentum is handled by the separate `cross_sectional_momentum` module** following
the Hou-Xue-Zhang architecture recommendation to avoid double-counting momentum in the
multifactor composite.

---

## Two-Phase Hook

```
pre_compute(universe_df, context):
    1. For each symbol, read raw factor inputs from dashboard_df:
       book_to_market, earnings_yield, quality_factor_score,
       low_vol_score, log_market_cap
    2. EXCLUDE tickers with a KNOWN market_cap < MULTIFACTOR_MICROCAP_THRESHOLD
       from z-scoring (they stay in the universe but receive a neutral 0.0 score)
    3. Z-score each factor across the known-cap, non-microcap population;
       winsorise at ±3. A name with NO reported market cap is not in that
       population (it never moves anyone's mean/std) but is z-scored against
       the population's statistics for Value / Quality / Low-Vol; its Size Z is
       NaN (never ranked as a zero cap)
    4. Average the AVAILABLE factors into Multifactor_Composite per symbol
       (a NaN factor is skipped and the mean renormalises over the rest);
       re-clip to ±3
    5. Write composite back to context.multifactor_scores[symbol]

compute(row, context):
    z = context.multifactor_scores.get(symbol, 0.0)
    score = tanh(z / 2)    # maps ±3 → approx ±0.96; maps 0 → 0
```

The `tanh` mapping ensures the score is bounded in [−1, +1] without hard clipping,
preserving relative ordering while bounding extremes.

---

## Factor Construction

```python
# Value
book_to_market = 1 / pb_ratio        # NaN if pb_ratio unavailable
earnings_yield = 1 / pe_ratio        # NaN if pe_ratio unavailable

# Quality = mean of whichever of {roe, operating_margin, gross_margin} are
# available this cycle (skip missing, never treat a missing one as 0.0);
# NaN when none of the three is present.
quality_factor_score = mean(available_among(roe, operating_margin, gross_margin))
# Until 2026-11-18 a ticker with none of the three fell back to -debt_to_equity
# (e.g. -1.5): a leverage ratio z-scored together with other tickers' margin
# fractions (0.15-0.35), i.e. mixed units. Removed; the factor is now NaN.
# The point-in-time read used for training (HistoricalStore.get_fundamentals_asof)
# uses the same definition. EDGAR backfill rows carry no gross margin.

# Low-Vol (negative realised vol → lower vol = positive score)
low_vol_score = −realized_vol_60d

# Size (negative log cap → smaller = positive score)
log_market_cap = log(market_cap)
Size_Z = −zscore(log_market_cap)
```

All missing fields → `NaN`, never `0.0` (CONSTRAINT #4). A NaN factor input gives a
NaN factor Z for that ticker and the composite is the mean of the factor Z's it does have
(graduated degrade: `mean(skipna=True)`, no 0-fill). A ticker with all-NaN factor inputs
has a NaN composite and scores 0.0 (neutral).

---

## Microcap Exclusion

Tickers with `market_cap < MULTIFACTOR_MICROCAP_THRESHOLD` ($300M) are excluded from
the cross-sectional z-scoring population. Including them would distort the cross-section:
a $100M company with a high book-to-market ratio is not comparable to a $10B company
with the same ratio — the former likely reflects distress, the latter value.

Microcap tickers:
- Still appear in the universe and receive advisory signals from all other modules.
- Receive `Multifactor_Composite = 0.0` (neutral) from this module specifically.
- Are never assigned a fabricated score.

**No market cap reported (NaN or non-finite) is not a microcap, and is now scored** (label fixed
2026-11-25, signals sweep P3; scoring changed 2026-11-26 by operator decision). It used to be
`fillna(0.0) < threshold`, i.e. labelled "microcap"; for one day it had its own bucket but still
scored 0.0. It now has its own bucket AND a score: the entry carries
`excluded_unknown_market_cap = True` (and `excluded_microcap = False`); Value, Quality and Low-Vol are
z-scored against the known-cap population's mean/std (the name is not in that population, so the
z-scores of every name WITH a cap are bit-identical to before); `Size_Z` is NaN, so the composite
is the mean over the factors it does have (graduated degrade, CLAUDE.md); `compute()` returns
`tanh(composite/2)` and appends "size factor unavailable (market cap not reported for <T>), composite
renormalised over the other factors" to the explanation (`Size=n/a`). A name with no other factor
either keeps the NaN-composite neutral 0.0 (`is_missing_input`). A missing cap is often a tiny
name: it is now scored on the other three factors anyway, the operator's call. Both the per-ticker
`compute()` and the base-class vectorized fallback share one code path, so they agree.
A real microcap (cap known and below the threshold) is still excluded.

**Duplicate `Symbol` rows** (fixed 2026-11-25, sweep P2): the row with the most measured inputs is
kept (earliest on a tie, so a NaN-filled duplicate never wins) and the dropped symbols are logged at
WARNING; everyone else scores. It used to raise `ValueError`.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| Name with no reported market cap | Scored on Value / Quality / Low-Vol only (Size left out, composite renormalised); explanation says the size factor was unavailable. Never ranked as a zero cap, never part of the z-scoring population. |
| Universe has < 2 non-microcap tickers | Z-scoring is meaningless. Composite defaults to 0.0 for all tickers. |
| `pb_ratio` or `pe_ratio` not available (yfinance NaN) | `book_to_market` and/or `earnings_yield` are NaN. Composite uses only available factors. If all four factors are NaN, composite = 0.0. |
| `realized_vol_60d` not available (< 62 bars) | `low_vol_score = NaN`. Composite built from remaining 3 factors. |
| Earnings not yet reported (stale) | `earnings_yield` may lag by up to 1 quarter. `FUNDAMENTALS_REFRESH_DAYS=1` ensures daily fundamentals updates, but the underlying data source (yfinance trailing-12M EPS) lags earnings releases by 1–2 days. |
| A ±inf input (one cell) | Fixed 2026-11-26: masked as missing before the z-score statistics, like NaN, so that ticker gets NaN for the factor and everyone else is scored on the finite cross-section. It used to make the mean/std non-finite and return NaN for the whole factor. An inf market cap is "unknown", like NaN. See [`docs/known_issues/signals_sweep_nonfinite_inputs_2026_11.md`](../known_issues/signals_sweep_nonfinite_inputs_2026_11.md). |
| One extreme outlier distorts z-scores | Winsorisation at ±3 standard deviations prevents any single outlier from collapsing the cross-sectional distribution. |
| Live Robinhood queue (`engine/advisory.py` → `StrategyEngine.evaluate_security`) | Fixed 2026-11-17 (scoring-parity Phase 1, reason C): the per-symbol row had no `Symbol` key, so the composite lookup missed and the module scored 0 on every live-queue symbol. The row now carries `Symbol`; `context_extras["multifactor_scores"]` reaches the context as before. See [`docs/known_issues/scoring_path_divergence_live_queue_2026_11.md`](../known_issues/scoring_path_divergence_live_queue_2026_11.md). |
| Universe rows arrive in a different order (pipeline vs live-queue context) | Fixed 2026-11-18: `_zscore_winsorize` takes the mean/std over a symbol-sorted copy (and returns the caller's order). The cross-sectional mean/std used to follow the input row order, and float sums are not associative, so the two paths' scores differed in the last bit on some `PYTHONHASHSEED` values (the scoring-parity test failed on seeds 3 and 7). Pinned by `tests/test_multifactor.py::test_zscore_winsorize_is_bit_identical_under_any_row_order` and `::test_pre_compute_is_bit_identical_whatever_the_row_order`. |

---

## Empirical Notes

- The `tests/test_multifactor.py` synthetic test confirms that a 50-stock universe
  with engineered high-value/high-quality/low-vol characteristics correctly assigns
  those names to the top quintile of `Multifactor_Composite`.
- The validation harness in `tests/test_validation_multifactor.py` is restricted to
  Low-Vol + Size (the two factors derivable from price/share-count data alone). Value
  and Quality require point-in-time historical fundamentals that yfinance's current
  snapshot cannot provide — extending to those factors requires PIT fundamental data
  from `HistoricalStore.get_fundamentals_history()` after ≥ 90 days of Phase 3 accumulation.
- **Weight note:** 15.0 in the points-scale system (where `contribution = score × weight`)
  is equivalent to an effective multiplier that ranges from −15 to +15 pts. This was
  rescaled from a proposed 0.15 relative weight that would have been numerically inert
  at this codebase's scoring scale.

---

## Backtest Validation (`multifactor_lowvol_size`, 2026-07 / 2026-08)

The `STRATEGY_REGISTRY` proxy for this module — `multifactor_lowvol_size`, the Low-Vol
+ Size sleeve only (Value and Quality require point-in-time historical fundamentals not
yet available, per the Empirical Notes above) — originally failed the MaxDD gate at
34.0% (>30%). Fixed 2026-07 by adding `SPY` as a benchmark-only trend-filter input,
gating exposure whenever `SPY < SMA(200)`.

| Metric | Before (2026-07) | After (2026-07) | Gate |
|---|---|---|---|
| Sharpe | 0.669 | 0.621 | > 0.50 ✅ |
| PBO | 0.000 | 0.000 | < 0.50 ✅ (unchanged) |
| DSR | 1.000 (shortcut) | 1.000 (shortcut) | > 0.95 ✅ |
| MaxDD | 34.0% | **21.1%** | < 30% ✅ (was FAIL) |
| `deployable` | False | **True** | |

### 2026-11-26: does the no-market-cap change affect validation?

- **`multifactor_lowvol_size`** (`_build_lowvol_size_adapter`): **no.** The adapter has its own
  vectorised Low-Vol + Size z-score (`_xsec_zscore`) and does not call `MultifactorSignal`; a
  ticker with no shares snapshot already drops out of the Size cross-section there (NaN Size).
  Its recorded results above stand.
- **`signal_replay_balanced_blend`** and anything built on `_signal_replay_panel`
  (`scripts/refresh_validations.py::_compute_signal_replay_panel`, the paper-rules replay): **yes,
  they could change.** The replay registers the live `MultifactorSignal`, builds `Market Cap` from
  point-in-time EDGAR `market_cap` (NaN wherever the PIT frame has none) and calls `pre_compute` +
  `compute` per (ticker, date). Those NaN-cap rows scored 0.0 before; they now carry a composite
  on the other factors, so the multifactor module's replayed scores, the blend's final scores and
  hence PBO / DSR / Sharpe / MaxDD can move. **No validation was run for this change**; the stored
  numbers for those strategies predate it and are stale until `python -m scripts.refresh_validations
  --strategies signal_replay_balanced_blend` is re-run (operator action).

  **Re-run 2026-11-27 at `main` `be8d709df` (contains #1506):** `signal_replay_balanced_blend` is
  still `deployable=True`: Sharpe 0.871 (0.8707), PBO 0.000, DSR 0.9999, MaxDD 16.0% (15.96%),
  universe coverage 101/101, horizon 2007-01-04..2026-11-27 (5,007 sessions). Against the
  2026-11-21 run: Sharpe +0.008, MaxDD +0.05 points; no verdict changed. See
  `docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-27 entry). The paper-rules replay
  (`paper_rules_family`), which uses the same panel, was re-run the same day: still
  `deployable=True`, Sharpe 0.912, PBO 0.333, DSR 0.9998, MaxDD 8.6%, V3R selected
  (`docs/signals/regime_multiplier.md`, 2026-11-27 entry).

See [PR #310](https://github.com/kevinmarko/Stockpy/pull/310) and
[`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md) for the
full 12-strategy series this fix was part of.

### 2026-08 addendum: `VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED` re-validation

`multifactor_lowvol_size` is a single-variant adapter (`n_trials=1`), so the `DSR =
1.000` above is the legacy shortcut value (`deflated_sharpe_ratio` never ran its real
computation for `n_trials<=1`), not a genuinely computed result. Re-run under
`settings.VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED=True` (same
2005-01-01–2024-12-31 window, real network-backed data) to close the gap left when
that flag was enabled operator-side on 2026-08-14 with no follow-up validation:

| Metric | Before (flag off) | After (flag on) | Gate |
|---|---|---|---|
| Sharpe | 0.621 | 0.611 | > 0.50 ✅ (minor data-refresh drift, not flag-driven) |
| PBO | 0.000 | 0.000 | < 0.50 ✅ (unchanged) |
| DSR | 1.000 (shortcut) | **0.999566** (real) | > 0.95 ✅ |
| MaxDD | 21.1% | 21.1% | < 30% ✅ (unchanged) |
| `deployable` | True | **True** (unchanged) | |

A forward check through 2026-08-01 (~19 months more live data) gives DSR=0.9999629,
the same conclusion. See
[`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md)'s
2026-08-17 entry for the full 5-strategy re-validation and methodology.


### 2026-08-18 Full Validation Run (`multifactor_lowvol_size`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 0.7384 |
| **PBO** | 0.0000 |
| **DSR** | 0.9996 |
| **Max Drawdown** | 13.78% |
| **Deployable** | ✅ True |

### 2026-08-21 addendum: tiered universe widening (real S&P 500 roster)

`STRATEGY_REGISTRY["multifactor_lowvol_size"]`'s universe changed from a hand-picked
9-name list (`["SPY", "AAPL", "JNJ", "XOM", "KO", "JPM", "PG", "INTC", "T"]`) to the
real, current S&P 500 constituent roster sourced live from
`universe_engine.get_sp500_constituents()` (`_XSEC_UNIVERSE_WIDE`, plus SPY — 504
total), via a new `scripts/refresh_validations.py::_load_wide_universe()` loader. SPY
remains a benchmark-only input for the adapter's Faber SMA-200 trend-gate overlay and is
excluded from the tradeable Low-Vol/Size cross-section itself, exactly as before. Since
this adapter's Low-Vol/Size scoring collapses per-ticker computation into date-indexed
columns before CPCV ever sees the data, CPCV cost is `O(dates)` regardless of ticker
count — the widened universe was free to apply here, and (unlike the other six affected
strategies) this one is also the sole adapter whose Size factor actually reads a
shares-outstanding number, so it remains the only member of the new
`_STRATEGIES_NEEDING_SHARES` set that still pays a live `yfinance` `fast_info` fetch per
ticker.

| Metric | Before (9-name hand list) | After (504-name real roster) | Gate |
|---|---|---|---|
| Sharpe | 0.675 | **0.979** | > 0.50 ✅ |
| PBO | 0.000 | 0.000 | < 0.50 ✅ (unchanged) |
| DSR | 0.999 | 1.000 | > 0.95 ✅ |
| MaxDD | 29.3% | **18.8%** | < 30% ✅ |
| `deployable` | True | **True** (unchanged) | |

The "before" row above is one of four `cross_sectional_momentum`/`relative_strength_xsec`/
`multifactor_lowvol_size`/`signal_replay_balanced_blend` rows that reported
near-identical Sharpe/PBO/DSR/MaxDD to 5-6 significant figures in the baseline capture
for this change — flagged as a possible harness-invocation bug in
`docs/VALIDATION_STRATEGY_FIX_LOG.md`'s 2026-08-21 entry, unresolved as of this writing;
read the "before" column with that caveat.

**Scope, honestly stated**: this widens BREADTH, not point-in-time survivorship-bias
correction — `universe_engine.get_sp500_constituents()` currently returns the same
current ~503-name roster for every historical date (Wikipedia's historical-changes table
was removed in 2026-08 and the FMP fallback needs an unconfigured API key in this
environment). See `docs/VALIDATION_STRATEGY_FIX_LOG.md`'s 2026-08-21 entry for the full
before/after table across all 7 affected strategies and the complete scope statement.

