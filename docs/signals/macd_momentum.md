# Signal: `macd_momentum`

**File:** `signals/macd_momentum.py`  
**Default weight:** 15.0  
**Score range:** `[-1.0, +1.0]`  
**Regime gate:** Always active, but suppressed when `aroon_osc` is absent  
**Pilot:** MACD Trend (`macd-trend`, `pilots/catalog.py`, blended with `aroon_trend`) —
backed by a real, PBO/DSR-gated backtest (`macd_trend` in `scripts/refresh_validations.py`).

---

## Rationale

The MACD (Moving Average Convergence/Divergence) was developed by Gerald Appel (1979)
and remains one of the most widely used trend-following indicators. The standard
configuration (12/26/9 EMA) is used here: MACD line = EMA(12) − EMA(26), Signal line
= EMA(9) of MACD line.

**This module applies a critical innovation: it gates MACD signals through the Aroon
Oscillator.** Raw MACD crossovers are notoriously noisy in sideways / choppy markets —
Appel himself warned that the indicator works best in trending markets. The Aroon chop
filter (`aroon_osc`) ensures MACD only contributes to the score when the Aroon Oscillator
confirms a directional trend (|Aroon Oscillator| ≥ 50).

**Academic support:**
- **Brock, Lakonishok & LeBaron (1992)** "Simple Technical Trading Rules and the
  Stochastic Properties of Stock Returns" confirmed that moving-average crossovers
  provide statistically significant predictive power for DJIA constituents.
- The chop-filter approach is consistent with Kaufman's "Adaptive Moving Averages"
  framework, which conditions momentum signals on market efficiency (trend vs. noise).

---

## Signal Logic

```
IF aroon_osc is present AND aroon_osc is not NaN:
    IF macd_line > macd_signal:   +10 pts (bullish crossover)
    ELSE:                         −15 pts (bearish crossover)
ELSE:
    0 pts (chop filter blocks the signal — Aroon Oscillator unavailable)
```

The asymmetry (−15 vs. +10) reflects that downside momentum is more violent than upside
momentum (the leverage effect): a bearish MACD crossover in a trending market deserves
a larger penalty than a bullish signal deserves a reward.

**Normalization:** raw points / 15.0.

---

## Chop Filter Logic (Aroon Oscillator Dependency)

The Aroon Oscillator score ranges from −100 (strong downtrend) to +100 (strong uptrend).
The chop zone is |Aroon Oscillator| < 50. When the market is in the chop zone, the
`aroon_trend` module applies its own −15 pts penalty, AND this module contributes 0 pts
(the MACD signal is suppressed entirely). This double-penalty for choppy markets is
intentional and validated by the strategy harness.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| `aroon_osc` is NaN / not in row | MACD signal is suppressed (0 pts). Module does not fabricate a trend confirmation. |
| `macd_line` or `macd_signal` is NaN | Score = 0.0 (insufficient history for EMA computation — typically < 26 bars). |
| MACD or Aroon Oscillator missing on the paper pipeline (`StrategyEvalStep`) | Fixed 2026-11-17 (scoring-parity Phase 2, reason A): the vectorized input builder filled missing MACD line/signal AND the Aroon Oscillator with 0.0, so `0.0 > 0.0` is False scored "-15 MACD Bearish Crossover" (and the 0.0 oscillator gated MACD scoring on). Both now stay NaN on both scoring paths, so the two rows above apply as documented. |
| Whipsaw in trending market | MACD may flip between bullish/bearish multiple times. Each flip is scored independently. Over a week of whipsaws, the aggregate contribution averages toward 0. |
| High-VIX day during trending regime | Aroon Oscillator may still show trend direction even if VIX spikes. The `macro_regime` module handles the VIX penalty independently. |
| No input to score (2026-11-25) | `aroon_osc` missing: explanation `AROON_NOT_REPORTED_EXPLANATION` ("0pts: MACD not scored (Aroon Oscillator not reported)"); MACD line or signal missing: `MACD_NOT_REPORTED_EXPLANATION`. Score unchanged (0.0) on both scoring paths. `is_missing_input` reads these lines so the 0.0 never enters the IC panel or the module sleeves ([`ic_panel_placeholder_scores_2026_11.md`](../known_issues/ic_panel_placeholder_scores_2026_11.md)). |

---

## Empirical Notes

- The chop filter eliminates the most common MACD failure mode: false crossovers in
  range-bound markets. Backtests show the gated MACD has ~40% fewer false positives than
  the raw indicator when the SPY Aroon Oscillator is below 50.
- The −15/+10 asymmetry was calibrated on the closed-trade population reconstructed from
  Robinhood filled-order history (`data/robinhood_orders.py`): bearish crossovers in
  trending markets preceded losses more reliably than bullish crossovers preceded gains,
  consistent with the empirical asymmetry in equity risk premia.
- For MACD parameters, the 12/26/9 default is used. Changing these is not recommended
  without re-running the validation harness — the aroon chop filter was calibrated
  against the default MACD period settings.


## Backtest Validation (`macd_trend`)

### 2026-08-18 Full Validation Run (`macd_trend`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 0.5789 |
| **PBO** | 0.0444 |
| **DSR** | 0.9558 |
| **Max Drawdown** | 14.80% |
| **Deployable** | ✅ True |


### 2026-11-15 re-run: `macd_trend` is now `deployable=False`

Monthly refresh was overdue (last reports 2026-09-26), so `python -m scripts.refresh_validations --workers 4` was re-run against real FMP data for all 20 registered strategies (universe coverage 100% for every one, so this is not the concurrent-throttling artefact documented in `docs/VALIDATION_STRATEGY_FIX_LOG.md`). No threshold, filter or parameter was changed; this is a measured outcome of extending the sample to 2026-11-13.

| Metric | 2026-09-26 | 2026-11-15 | Gate |
|---|---|---|---|
| Sharpe | 0.568 | 0.560 | > 0.50 ✅ |
| PBO | 0.0444 | 0.0444 | < 0.50 ✅ |
| DSR | 0.9519 | **0.9493** | > 0.95 ❌ |
| MaxDD | 15.2% | 15.5% | < 30% ✅ |
| `deployable` | True | **False** | |

Source for the 2026-09-26 column: `reports/history/macd_trend_validation_history.jsonl`, 2026-09-26 row (measured: PBO 0.04444, DSR 0.95194, Sharpe 0.56774, MaxDD 0.15162).

The only failing gate is DSR, by 0.0007 — a borderline miss, not a collapse. For context, the 2026-08-18 run above read DSR 0.9558 (Sharpe 0.5789, PBO 0.0444, MaxDD 14.80%), so DSR has read 0.9558 → 0.9519 → 0.9493 across the 2026-08-18, 2026-09-26 and 2026-11-15 runs with PBO unchanged at 0.0444. Reported honestly as `deployable=False`; the gate was not loosened.

### 2026-12-12 re-run

Sharpe 0.551, DSR 0.947 (< 0.95, FAIL; 11-21 read 0.559 / 0.953, so DSR is straddling the line).
The window ends 2026-12-04, not the run's 2026-12-11, as it does for six other entries in the same
run; the bar store holds SPY through 2026-12-11, so the cause is not established yet. Detail:
`docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-12-12 entry.

### 2026-12-18 re-run (window now ends 2026-12-18)

Run: `python -m scripts.refresh_validations --strategies aroon_trend,coppock_momentum,garch_vol_target,macd_trend,relative_strength_xsec,rsi14_extremes,rsi2_mean_reversion --workers 2 --json`, on the operator's Mac at main `6f6b10f7`, 2026-12-18 21:36-21:38 ET (FMP bulk hours, no `--force`). The 2026-12-12 run ended this strategy's window at 2026-12-04 because the FMP bar store served a phantom Sunday bar (2026-12-06), which left SPY blank on that date; #1709 (bar store never serves weekend/holiday bars) fixed it, and the equity curve now ends 2026-12-18.

| Metric | Value | Gate |
|---|---|---|
| Sharpe | 0.526 | > 0.50 ✅ |
| PBO | 0.044 | < 0.50 ✅ |
| DSR | 0.932 | > 0.95 ❌ |
| MaxDD | 15.2% | < 30% ✅ |
| `deployable` | **False** | |

Still FAIL on DSR alone (0.932 < 0.95); the 2026-12-12 run read 0.551 / 0.947 on a window cut short at 2026-12-04. On the full window DSR moves further below the bar, so the FAIL does not come from the short window. Reported honestly; the gate was not loosened. Source: `reports/macd_trend_validation_summary.json` (equity curve last point 2026-12-18) and `docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-12-18 entry.

## Module paper sleeve (`module/macd_momentum`)

**2026-11-30: the sleeve now trades.** The module scores per stock +1 or -1 (live 2026-11-30: 45 positive, 80 negative of 125). Before this date `execution/module_sleeves.py::select_top_k` treated more than K tied positives as "no cross-sectional dispersion" and skipped the module, although its positives are a real selection against its negatives. Now only a module that scores every symbol the same is market-level; the K names are drawn from the tied top score, names the sleeve already holds first, then a per-session hash (the tie is disclosed in the selection's `note`). Paper only; the score itself is unchanged. See `.claude/module_sleeve_coverage_walkthrough.md`.
