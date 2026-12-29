# Signal: `rsi2_mean_reversion`

**File:** `signals/rsi2_mean_reversion.py`  
**Default weight:** 10.0  
**Score range:** `[0.0, +1.0]` (long-only — no negative scores)  
**Regime gate:** `is_active_in_regime()` returns `False` in RECESSION, CREDIT EVENT, or VIX > 30  
**Pilot:** Dip Buyer (`dip-buyer`, `pilots/catalog.py`) — backed by a real, PBO/DSR-gated
backtest (`rsi2_mean_reversion` in `scripts/refresh_validations.py`).

---

## Rationale

RSI(2) mean reversion is the single most back-tested short-term strategy in the retail
quant literature:

> **Reference:** Connors, L., & Alvarez, C. (2009). *Short-Term Trading Strategies
> That Work*. TradingMarkets Publishing Group.

The strategy exploits the well-documented tendency of large-cap stocks to temporarily
dip below their 200-day SMA during otherwise-uptrending markets. Key findings:

- **2-period RSI** is far more sensitive than RSI-14: it can reach single-digit levels
  within 1–3 bars of a pullback, whereas RSI-14 takes 2–3 weeks to reach 30.
- **Trend filter (Close > SMA-200):** Only long in uptrends. In downtrends, RSI(2) < 10
  is the *beginning* of a larger decline, not a bounce. The trend filter alone eliminates
  most drawdown exposure from the 2008–2009 period.
- **Exit at Close > SMA-5 (already-reverted guard):** If the stock has already bounced
  back above its 5-day SMA, the entry thesis (oversold bounce) has already played out.
  Firing a new entry at that point is chasing, not mean-reverting.

---

## Signal Logic

```python
IS_ACTIVE:
    market_regime NOT IN {RECESSION, CREDIT EVENT}
    AND vix <= 30.0

SCORE (when active):
    trend_filter   = (Close > SMA_200)           # primary long-only gate
    reversal_guard = (Close > SMA_5)             # already reverted
    oversold       = (RSI_2 < oversold_threshold)  # default threshold = 10

    IF NOT trend_filter:  score = 0.0
    IF reversal_guard:    score = 0.0   (bounce already happened)
    IF oversold:
        score = (oversold_threshold - RSI_2) / oversold_threshold
        # RSI_2 = 0 → score = 1.0; RSI_2 = 10 → score = 0.0 (boundary)
    ELSE:
        score = 0.0
```

**Key property:** score is strictly non-negative (long-only signal). The `SignalAggregator`
adds this module's contribution only in the positive direction to the weighted sum.

---

## Regime Gate (`is_active_in_regime`)

```python
def is_active_in_regime(self, macro: MacroEconomicDTO) -> bool:
    if macro.market_regime in {"RECESSION", "CREDIT EVENT"}:
        return False
    if macro.vix > 30.0:
        return False
    return True
```

When `is_active_in_regime` returns `False`, the `SignalAggregator` skips this module
entirely — `compute()` is not called and the module contributes 0 pts to `final_score`.
This is more reliable than relying on `compute()` to self-zero because:
1. It is enforced centrally in the aggregator, not in module logic.
2. The suppression appears in `score_log` as an explicit "suppressed by regime gate" entry.
3. Future modifications to the module cannot accidentally re-enable it in adverse regimes.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| `RSI_2` not computed (< 5 bars of price history) | Score = 0.0 (insufficient history). No fabrication. |
| `SMA_200` not computed (< 200 bars) | Trend filter defaults to `False` → score = 0.0 (conservative: no signal when trend is uncertain). |
| `SMA_200` filled with 0.0 upstream (paper pipeline, before 2026-11-17) | Fixed (scoring-parity Phase 2): `processing_engine.calculate_technical_metrics` and the StrategyEvalStep input builder turned a missing SMA(200) into 0.0, so `Close > 0` read as an uptrend and the oversold long could fire on new listings / IPO scan candidates with < 200 bars. Both keep NaN now, so the row above holds on both scoring paths. |
| `SMA_5` not computed (< 5 bars) | Reversal guard defaults to `True` (conservative: treats unknown as already-reverted, no entry). |
| VIX = 29.9 (just below threshold) | Module is active. The −5 pts from `macro_regime.killSwitch` (if Sahm ≥ 0.5) may still suppress the overall score below BUY threshold. |
| RSI(2) stuck below 10 for 5+ consecutive bars | Score stays near 1.0 each bar. The advisory system does not send repeated BUY signals for a held position — the holding-aware overlay (Case B/C) applies at the `engine/advisory.py` level. |

---

## Empirical Finding (Backtest — from `tests/test_validation_rsi2.py`)

Running the strategy over SPY 2000–2023 via `validation.harness`:

| Variant | Notes |
|---------|-------|
| **Gated (trend filter + regime gate)** | Passes validation harness: PBO < 0.5, DSR > 0.95, net Sharpe > 0.50, max drawdown < 30%. |
| **Ungated (no regime gate)** | The strategy's **own trend filter** (Close > SMA-200) already fully excludes 2008 exposure — the long-only trend filter's protective effect is load-bearing in 2008. The regime gate (VIX > 30 suppression) adds meaningful additional protection primarily for **2020** (COVID crash Q1). |

**Implication:** Removing the `is_active_in_regime()` VIX gate would leave the strategy
exposed to the March 2020 draw-down. The 2008 immunity comes from the trend filter, not
the regime gate — but both are required for full coverage of historical stress episodes.

---

### 2026-12-28 stored re-run: FAIL (was pass)

Window ends 2026-12-24, main `57a3cd3a`, live Mac. Sharpe 0.575 → **0.455** (gate > 0.50), DSR 0.995 → 0.980,
PBO 0.000, MaxDD 8.6%. Likely cause, per `docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-12-28): trading cost is now
charged on measured turnover (0.064 a day against 0.01 typed).

## Position-Level Notes

The module scores the **entry** condition. Exit conditions are position-management rules:
- **5-bar time stop:** not implemented in `SignalModule.compute()` (which is stateless);
  would need to be tracked in `OrderManager` or a position-age field.
- **Close > SMA-5 exit:** the "already-reverted guard" prevents a new *entry* when the
  bounce has already occurred, but does not generate an explicit exit signal for an open
  position. The `aroon_trend` and `macd_momentum` modules naturally flip negative as
  the stock mean-reverts — aggregate score drops → HOLD or RISK REDUCE advisory follows.

---

## Backtest Validation (`rsi2_mean_reversion`, 2026-08)

The `rsi2_mean_reversion` adapter (`scripts/refresh_validations.py::_build_rsi2_adapter`) implements
the canonical Connors & Alvarez (2009) RSI(2) mean-reversion rule on SPY with two causal risk overlays:
1. **Faber (2007) SMA-200 Trend Filter:** Only enter on oversold pullbacks (`RSI(2) < 10`) when
   `Close > SMA(200)`. When `Close <= SMA(200)` (structural downtrends/bear markets), the gate remains
   strictly closed.
2. **Stateful Reversal Holding:** Enter long at `RSI(2) < 10` in an uptrend, forward-fill position
   holding statefully until `Close > SMA(5)` (reversion achieved) or until trend is broken (`Close <= SMA(200)`).
3. **Price-Derived Risk-Off Gate:** Suppresses exposure during rapid crash velocity (5-day return < −6%)
   or deep peak-to-trough drawdowns (> 20%).
4. **Empirically-Measured Turnover Alignment:** Connors RSI(2) on SPY triggers ~10–12 trades per year,
   each lasting 2–4 days. Real two-sided turnover is ~0.008/day (~20% annual turnover). Declared turnover
   in `STRATEGY_REGISTRY` was corrected from `0.02` (which overstated cost drag by 2.5x) to `0.01`
   (a conservative round number with a safety buffer above empirical 0.008/day).

| Metric | Value | Gate | Result |
|---|---|---|---|
| Sharpe | **0.542** | > 0.50 | ✅ PASS |
| PBO | **0.000** | < 0.50 | ✅ PASS (single variant) |
| DSR | **1.000** | > 0.95 | ✅ PASS |
| MaxDD | **7.5%** | < 30% | ✅ PASS |
| `deployable` | **True** | | ✅ **DEPLOYABLE** |

**Verdict:** Stateful position holding to `Close > SMA(5)` combined with Faber SMA-200 trend gating and
empirically-measured turnover correction (0.02 → 0.01) achieves a robust, net-of-cost Sharpe of 0.542 with
minimal drawdown (7.5%), fully clearing all four validation gates without parameter cherry-picking or lookahead.

See [`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md) for the full strategy fix history.


### 2026-08-18 Full Validation Run (`rsi2_mean_reversion`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 0.5925 |
| **PBO** | 0.0000 |
| **DSR** | 0.9957 |
| **Max Drawdown** | 8.13% |
| **Deployable** | ✅ True |

### 2026-12-18 re-run (window now ends 2026-12-18)

Run: `python -m scripts.refresh_validations --strategies aroon_trend,coppock_momentum,garch_vol_target,macd_trend,relative_strength_xsec,rsi14_extremes,rsi2_mean_reversion --workers 2 --json`, on the operator's Mac at main `6f6b10f7`, 2026-12-18 21:36-21:38 ET (FMP bulk hours, no `--force`). The 2026-12-12 run ended this strategy's window at 2026-12-04 because the FMP bar store served a phantom Sunday bar (2026-12-06), which left SPY blank on that date; #1709 (bar store never serves weekend/holiday bars) fixed it, and the equity curve now ends 2026-12-18.

| Metric | Value | Gate |
|---|---|---|
| Sharpe | 0.575 | > 0.50 ✅ |
| PBO | 1-trial (single fixed setting: passes the PBO gate by convention, unmeasured) | < 0.50 ✅ |
| DSR | 0.995 | > 0.95 ✅ |
| MaxDD | 8.2% | < 30% ✅ |
| `deployable` | True | |

Verdict unchanged (deployable). Source: `reports/rsi2_mean_reversion_validation_summary.json` (equity curve last point 2026-12-18) and `docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-12-18 entry.


## Backfill-Screen Live Meta-Labeler Bridge

This signal is eligible for the `ml/forecast_backfill.py` meta-labeler bridge.
- **Registry Key**: `meta_labeler_backfill_rsi2_mean_reversion`
- **Live Horizon**: 10 days (default)
- **Measured DSR/PBO**: Pending a successful run (requires explicit opt-in).
- **Feature-Compatibility Caveat**: RESOLVED — the live per-ticker row (`strategy_engine.py::evaluate_security()`) was widened with the 9 previously-missing feature names this signal (and its 5 siblings) declare, genuinely computed in `processing_engine.py`/`ml/forecast_backfill.py`, not merely whitelisted. `check_feature_compatibility()` now returns `True` for this signal's real `meta_label_features` (see `tests/test_train_meta_labelers.py::TestSixEligibleSignalsFeatureCompatibility`). A trained model for this signal can now actually reach `global_meta_registry` once it separately clears the DSR/PBO deployability gate (unchanged by this fix).
- **Same formulas as live (2026-12)**: the backfill trainer now computes `RSI_14`/`RSI_2` with the live Wilder RSI; this also changes the RSI(2) entries it trains on, which used a 2-day simple mean. Price levels are no longer features either (later splits leak into them). A backfill model trained before this is refused until retrained, and a bet with a missing feature gets no probability (new entry sized at 0). See `docs/architecture/ml-and-reports.md`.
