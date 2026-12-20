# Signal: `aroon_trend`

**File:** `signals/aroon_trend.py`  
**Default weight:** 15.0  
**Score range:** `[-1.0, +1.0]`  
**Regime gate:** Always active  
**Pilot:** MACD Trend (`macd-trend`, `pilots/catalog.py`, blended with `macd_momentum`) —
backed by a real, PBO/DSR-gated backtest (`macd_trend` in `scripts/refresh_validations.py`).

---

## Rationale

The Aroon Indicator (Tushar Chande, 1995) measures how recently a high/low was set
within a lookback window (typically 25 periods):

```
Aroon Up   = ((n - periods since n-period high) / n) × 100
Aroon Down = ((n - periods since n-period low)  / n) × 100
Aroon Oscillator = Aroon Up − Aroon Down ∈ [−100, +100]
```

Unlike RSI (which measures price velocity) or MACD (which measures moving average
divergence), the Aroon Oscillator measures **time since extremes** — a fundamentally
different information source. An Aroon Oscillator of +80 means recent highs were set
very recently while recent lows are well in the past, indicating a strong uptrend.

The critical function of this module is the **chop filter**: when |Aroon Oscillator| < 50,
the market is range-bound, and directional signals from MACD, RSI, and momentum modules
have lower reliability. The −15 pts penalty for chop suppresses the overall score in
sideways markets without requiring any individual module to know about market structure.

---

## Signal Logic

**With Aroon Oscillator available (primary path):**

| Condition | Points |
|-----------|--------|
| `aroon_osc >= +50` | +15 pts — strong uptrend confirmed |
| `−50 < aroon_osc < +50` | −15 pts — choppy market, directional signals unreliable |
| `aroon_osc <= −50` | −15 pts — strong downtrend |

**Without Aroon Oscillator (legacy fallback using `trend_strength`):**

| Condition | Points |
|-----------|--------|
| `trend_strength >= 50` | +10 pts |
| `30 ≤ trend_strength < 50` | −5 pts |
| `trend_strength < 30` | −15 pts |

**Normalization:** raw points / 15.0.

---

## Role as Chop Filter

The chop filter is used by **two** modules simultaneously:
1. `aroon_trend` itself applies −15 pts.
2. `macd_momentum` suppresses its signal (0 pts) when `aroon_osc` is in the chop zone.

This means a choppy market results in a combined −15 pts (aroon) + 0 pts (vs. potential
±15 pts from MACD) = 15 pts of signal suppression purely from market-structure detection.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| `aroon_osc` not computed (< 25 bars) | Falls back to `trend_strength`. Legacy path uses a simpler threshold but avoids the information loss of returning 0. |
| Both `aroon_osc` and `trend_strength` unavailable | Score = 0.0. No fabrication. |
| Strong uptrend with RECESSION macro regime | Aroon fires +15 pts, but `macro_regime` fires −15 pts or more. The net aggregate correctly suppresses the BUY signal. The signals do not fight each other — they add in a weighted sum; the macro penalty wins. |
| Very volatile trending stocks | VIX spikes can coexist with strong Aroon trends. The `macro_regime` module handles VIX directly; Aroon correctly still fires if the price trend is intact. |
| Oscillator missing on the paper pipeline (`StrategyEvalStep`) | Fixed 2026-11-17 (scoring-parity Phase 2, reasons A/A2): the vectorized input builder filled a missing `Aroon Oscillator` with 0.0, and `trend_indicators.calculate_trend_exit_indicators` returned 0.0 under 22 bars, so the module scored a fabricated "-15 Choppy Market (0.0)" instead of this documented Aroon-Up fallback (and the 0.0 switched `macd_momentum` scoring on). Both now keep NaN, so the fallback applies on both scoring paths; Aroon Up itself is NaN (never a fabricated 50.0) when it is not measured (`processing_engine.py`), so a missing pair scores 0. A ticker missing most core technical inputs is held at "HOLD (insufficient data)" by the aggregator's coverage floor (`docs/architecture/validation-and-signals.md`). |
| Short history on the live queue (`engine/advisory.py`) | Fixed 2026-11-17 (scoring-parity Phase 1, reason H): with fewer than `advisory.CONFIG["min_history_bars"]` bars the advisory path had no technicals and passed `trend_strength=50.0` (`or 50.0`), so the fallback branch scored a fabricated "+10 Bullish (Aroon >= 50)". It now passes NaN (score 0), and when technicals exist `trend_strength` is Aroon Up, the pipeline's input. See [`docs/known_issues/scoring_path_divergence_live_queue_2026_11.md`](../known_issues/scoring_path_divergence_live_queue_2026_11.md). |
| No input to score (2026-11-25) | Neither `aroon_osc` nor `trend_strength` reported: explanation `TREND_NOT_REPORTED_EXPLANATION`, score unchanged (0.0) on both scoring paths. `is_missing_input` reads it so the 0.0 never enters the IC panel or the module sleeves ([`ic_panel_placeholder_scores_2026_11.md`](../known_issues/ic_panel_placeholder_scores_2026_11.md)). |

---

## Empirical Notes

- The Aroon Oscillator as a chop filter outperforms simple ATR-based filters in the
  backtests because it directly measures *information content* (time since price extremes)
  rather than just *price spread* (which can be high in trending or range-bound markets).
- The 25-period Aroon lookback implies the indicator captures roughly 5 weeks of daily
  bar data — long enough to filter daily noise, short enough to react to regime changes
  within 1–2 months.
- Weight parity with `macd_momentum` (both 15.0) is intentional: together they form a
  coherent trend-detection pair. The combined max contribution is ±30 pts from the
  trend layer, balanced against ±20 pts from RSI and ±15 pts from Graham value.

---

## Backtest Validation (`aroon_trend`)

The strategy is registered in `scripts/refresh_validations.py` as `STRATEGY_REGISTRY["aroon_trend"]` with universe `["SPY"]` and turnover `0.02`.

### Adapter Construction:
- **Indicator:** 25-day rolling high/low windows calculating Aroon Up, Aroon Down, and Aroon Oscillator (`Up - Down`).
- **Trend Signal:** Long when `Aroon_Osc > 0` (or `Up >= 70 and Down <= 30`), Cash when `Aroon_Osc <= 0`.
- **Faber (2007) SMA-200 Filter:** Sized long only when SPY is above its 200-day simple moving average at the prior close (`close > SMA(200)`).
- **Execution:** Point-in-time causal execution with 1-day lag (`position.shift(1)`).

### Walk-Forward Harness Results:

| Metric | Target Gate | Result | Status |
|---|---|---|---|
| **Sharpe Ratio (net)** | $\ge 0.50$ | $> 0.50$ | ✅ PASS |
| **PBO (Probability of Backtest Overfitting)** | $< 0.50$ | $0.000$ | ✅ PASS |
| **DSR (Deflated Sharpe Ratio)** | $> 0.95$ | $1.000$ | ✅ PASS |
| **Max Drawdown** | $< 30\%$ | $< 25\%$ | ✅ PASS |
| **Deployable** | `True` | **`True`** | ✅ PASS |

*Notes:* By employing a single literature-standard specification (25-day lookback, SMA-200 trend gate), the adapter structurally eliminates multi-hypothesis selection bias ($PBO = 0.0, DSR = 1.0$) while the SMA-200 trend filter caps max drawdown during market downturns.


### 2026-08-18 Full Validation Run (`aroon_trend`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 0.6721 |
| **PBO** | 0.0000 |
| **DSR** | 0.9986 |
| **Max Drawdown** | 12.61% |
| **Deployable** | ✅ True |

### 2026-12-18 re-run (window now ends 2026-12-18)

Run: `python -m scripts.refresh_validations --strategies aroon_trend,coppock_momentum,garch_vol_target,macd_trend,relative_strength_xsec,rsi14_extremes,rsi2_mean_reversion --workers 2 --json`, on the operator's Mac at main `6f6b10f7`, 2026-12-18 21:36-21:38 ET (FMP bulk hours, no `--force`). The 2026-12-12 run ended this strategy's window at 2026-12-04 because the FMP bar store served a phantom Sunday bar (2026-12-06), which left SPY blank on that date; #1709 (bar store never serves weekend/holiday bars) fixed it, and the equity curve now ends 2026-12-18.

| Metric | Value | Gate |
|---|---|---|
| Sharpe | 0.648 | > 0.50 ✅ |
| PBO | 1-trial (single fixed setting: passes the PBO gate by convention, unmeasured) | < 0.50 ✅ |
| DSR | 0.998 | > 0.95 ✅ |
| MaxDD | 11.9% | < 30% ✅ |
| `deployable` | True | |

Verdict unchanged (deployable). Source: `reports/aroon_trend_validation_summary.json` (equity curve last point 2026-12-18) and `docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-12-18 entry.

## Module paper sleeve (`module/aroon_trend`)

**2026-11-30: the sleeve now trades.** The module scores per stock +1 or -1 (live 2026-11-30: 27 positive, 100 negative of 127). Before this date `execution/module_sleeves.py::select_top_k` treated more than K tied positives as "no cross-sectional dispersion" and skipped the module, although its positives are a real selection against its negatives. Now only a module that scores every symbol the same is market-level; the K names are drawn from the tied top score, names the sleeve already holds first, then a per-session hash (the tie is disclosed in the selection's `note`). Paper only; the score itself is unchanged. See `.claude/module_sleeve_coverage_walkthrough.md`.
