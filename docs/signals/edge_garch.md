# Signal: `edge_garch`

**File:** `signals/edge_garch.py`  
**Default weight:** 35.0  
**Score range:** `[-1.0, +1.0]`  
**Regime gate:** Always active  
**Pilot:** Edge & Volatility (`edge-garch`, `pilots/catalog.py`) — backed by a real,
PBO/DSR-gated backtest (`garch_vol_target` in `scripts/refresh_validations.py`): a
RiskMetrics EWMA vol-timing proxy on SPY (a full per-day GJR-GARCH MLE refit across 20
years of history is prohibitively slow and lookahead-risky — see the adapter's docstring).
This backtest covers only the GARCH tail-risk-veto half of the live signal; the
`edge_ratio` half (depends on real closed-trade history, scored since 2026-11-22) still isn't backtested
standalone — same narrower-proxy precedent as the `multifactor` Pilot's own backtest.

---

## Rationale

This module combines two related ideas:

1. **Mathematical edge** — is the strategy's historical payoff ratio above or below
   break-even? A Kelly bet requires `p × b > (1 − p)`; when the edge ratio (avg win /
   avg loss) is below 0.8, a bet will have negative expected value regardless of win rate.

2. **GARCH tail risk** — GJR-GARCH volatility captures asymmetric volatility clustering
   (leverage effect): downward price moves amplify subsequent volatility more than upward
   moves of the same magnitude (Glosten, Jagannathan & Runkle, 1993).

The weight of 35.0 reflects that these two factors together act as a per-symbol
risk-gate: a stock with a strong macro tailwind (macro_regime) but extreme GARCH vol or
negative edge should still be sized conservatively.

---

## Signal Logic

| Condition | Points |
|-----------|--------|
| `edge_ratio >= 1.2` | +15 pts — strong mathematical edge |
| `0.8 <= edge_ratio < 1.2` | 0 pts — edge within noise band |
| `edge_ratio < 0.8` | −15 pts — negative mathematical edge |
| `garch_vol > 0.40` (40% annualised) | −20 pts — extreme tail risk |

**Normalization:** raw points / 35.0.

`garch_vol` is the GJR-GARCH(1,1,1) annualised volatility from
`technical_options_engine.estimate_gjr_garch_volatility()`, which falls back to the
20-day historical standard deviation when the `arch` library fails to converge.

---

## GJR-GARCH Background

Standard GARCH(p,q) models symmetric volatility responses. GJR-GARCH adds an
asymmetric term `γ * I(εₜ₋₁ < 0) * εₜ₋₁²` to capture the leverage effect.
The `arch ≥ 8.0` library call is `model.fit(update_freq=0, disp='off')` with **no**
`method=` kwarg — earlier versions used `method='slsqp'` explicitly but that argument
was removed in arch 8.0. If you see `"got an unexpected keyword argument 'method'"`, a
dependency upgrade re-introduced the old call signature.

---

## Failure Modes

| Failure | Behaviour |
|---------|-----------|
| `arch` library API break (method= kwarg) | Falls back to 20-day historical std. Warning logged. Edge signal still computed from `edge_ratio`. |
| `edge_ratio` not available | 0 pts from edge component — module still computes GARCH penalty. A symbol with fewer than `EDGE_RATIO_SCORING_MIN_TRADES` measurable past closed trades (or no bars) scores with NaN, never a fabricated `0.0` (see *Edge Ratio input* below). `compute()` and `compute_vectorized` score only `notna() & > 0.0`. When the `edge_ratio` or `garch_vol` *column* is absent from the batch frame, `compute_vectorized` defaults it to NaN (2026-11; was `pd.Series(0.0)`): decision-identical, because edge scores only `notna() & > 0.0` and GARCH only `notna() & > 0.40` (`tests/test_scoring_signals.py::TestEdgeGarchAbsentColumns`). |
| Insufficient price history (< 20 bars) | GARCH estimator returns NaN → no GARCH penalty applied. Module does not fabricate a score. |
| `garch_vol` between 0.25 and 0.40 | No penalty applied — the 0.40 threshold is intentionally conservative to avoid false positives on legitimately volatile growth stocks. |
| RS-MACD fed as `edge_ratio` (live queue) | Fixed 2026-11-17 (scoring-parity Phase 1, reason F): `engine/advisory.py` passed the RS-MACD slope as `edge_ratio`. It scored nothing only because RS-MACD was NaN without SPY; once SPY was wired in (reason E) it would have scored ±15 from a number that is not an Edge Ratio. The advisory path no longer takes `edge_ratio` from technicals; since 2026-11-22 it scores the realized Edge Ratio below, the same value as the pipeline. See [`docs/known_issues/scoring_path_divergence_live_queue_2026_11.md`](../known_issues/scoring_path_divergence_live_queue_2026_11.md). |
| Neither input usable (2026-11-25) | No usable edge ratio (NaN or <= 0, the module's own test) and no GARCH vol: explanation `EDGE_GARCH_NOT_REPORTED_EXPLANATION`, score 0.0 as before on both scoring paths; one usable input stays silent. `is_missing_input` reads the line so the placeholder never enters the IC panel or the module sleeves ([`ic_panel_placeholder_scores_2026_11.md`](../known_issues/ic_panel_placeholder_scores_2026_11.md)). |

---

## Edge Ratio input (realized MFE/MAE, wired into scoring 2026-11-22)

Until 2026-11-22 the `edge_ratio` half never scored: `StrategyEvalStep` set the
dashboard's `Edge Ratio` to NaN before scoring, the real value was computed only
afterwards by `EvaluationEngine.evaluate_portfolio()` for display, and the advisory /
live-queue path passed NaN on purpose to match. Found in the daemon review round 3
(#1283).

Now both scoring paths score the same per-symbol value, built once per cycle before
scoring:

* **Source:** the `transactions_store` `trades` ledger's closed trades, read once per
  cycle through `sizing.kelly.cached_closed_trades` (inside `sizing_cycle_cache()` that
  is the same read Kelly makes), **model trades only** since 2026-11-23:
  `execution/model_trade_policy.py::filter_model_trades(closed, strategy_col="strategy")`
  keeps the `settings.MODEL_TRADE_STRATEGIES` allowlist (default `main_pipeline`), drops
  option contracts and the operator's `EXCLUDED_TRADES`, with no date cut. Before, a
  manual MCP trade or a non-model strategy's trade moved the score. Wrapper:
  `pipeline/advisory_inputs.py::build_scoring_edge_ratio_map`; math:
  `evaluation_engine.py::scoring_edge_ratios`.
* **Metric:** `mean(MFE) / mean(MAE)` over the symbol's most recent
  `EDGE_RATIO_SCORING_LOOKBACK_TRADES` (default 20) *measurable* closed trades, each
  measured on the cycle's bars from its entry through its exit with the same side-aware
  excursion math as `calculate_edge_ratio` (long: MFE = rise above entry, MAE = drop
  below; short swapped).
* **Unmeasurable trades are skipped** (2026-11-23), never counted toward the minimum:
  * *Truncated hold* — the entry predates the symbol's first bar (New York session date
    on daily bars, exact stamp on intraday bars). Before, the excursion was taken from
    the first bar to the exit against the old entry price: a $150 entry thirteen months
    ago against bars starting near $185 gave a huge MFE, MAE 0 and a spurious +15.
  * *One-session hold on daily bars* — entry and exit in the same New York session. The
    "excursion" would only be where the fill sat inside that day's range. Holds of two or
    more sessions, and any hold measured on intraday bars, are kept.
  * *Scale mismatch on daily bars* — the vendor adjusts bars for splits and dividends in
    place, but `entry_price` is the raw fill. A trade whose entry price lies outside the
    entry session's `[Low × (1 − tol), High × (1 + tol)]` (`EDGE_RATIO_SCALE_TOLERANCE`,
    default 0.02), or whose entry session has no bar, is skipped. A same-scale
    regular-hours fill is always inside its day's range, so this catches splits and large
    re-adjustments.
  * An unknown side, a missing entry, or no bars in the hold window (as before).
* **Shrinkage:** the ratio is pulled toward neutral 1.0 by sample size before the
  thresholds above: `r_shrunk = (n × r + k × 1.0) / (n + k)`, with `n` the measurable
  trades used and `k = EDGE_RATIO_SCORING_PRIOR_TRADES` (default 10; 0 = no shrinkage).
  At the minimum (n = 10, k = 10) a raw ratio needs ≥ 1.4 to score +15 and < 0.6 to score
  −15.
* **Minimum:** fewer than `EDGE_RATIO_SCORING_MIN_TRADES` (default **10** since
  2026-11-23, operator-approved; was 3) measurable trades, or a mean MAE below 1e-12,
  gives NaN — 0 points, never a fabricated 0.0. `EDGE_RATIO_SCORING_LOOKBACK_TRADES` is
  raised to the minimum when set below it. With the ledger young, most symbols score NaN
  for now.
* **Honest limitations:** daily bars' High/Low cover whole sessions, so the entry- and
  exit-day bars can include prices outside the exact hold. A small dividend
  re-adjustment that stays inside the scale tolerance is not detected and biases that
  trade's excursions by the adjustment size. Intraday bars get no scale check. Only the
  cycle's bars are used, so a hold older than the bar window is unmeasurable rather than
  backfilled.
* **Dynamic weights:** the score definition changed on 2026-11-22 (#1284) and again on
  2026-11-23, so the live IC for `edge_garch` uses only panel days on/after 2026-11-24 (the first session after the change deploys: the score panel keeps the first row written each day, so 2026-11-23 rows may predate it)
  (`signals/dynamic_weights.py::MODULE_DEFINITION_CUTOVERS`); the module reads `immature`
  there until enough days mature.
* **Lookahead-free:** a symbol's "as of" is its last bar. Only trades whose exit is at or
  before it count (New York session date for daily bars), and no bar after a trade's
  exit is read. Perturbation tests: `tests/test_edge_ratio_scoring_inputs.py`.
* **Per-trade and display paths (2026-11-23):** the scoring path's scale check above
  (#1291) has a counterpart in `calculate_edge_ratio` and the `evaluate_portfolio`
  display column: `EvaluationEngine._entry_unmeasurable_reason` leaves MFE/MAE NaN when
  the raw fill is outside the hold's first bar ± 2% (`fill_outside_entry_bar`; a 4:1
  split after entry used to show a ~75% MAE there) or, on daily bars, when that first
  bar is not the entry session (`entry_bar_missing`). Same ~2% dividend-bias limit.
* **Wiring:** paper pipeline — `StrategyEvalStep` writes the map into the `Edge Ratio`
  column before `_build_scoring_inputs` (`vec_df['edge_ratio']`) and uses it for the
  per-ticker fallback's `edge_ratio_val`; `evaluate_portfolio()` then overwrites the
  column with its display value (latest trade, open or closed). Live queue —
  `build_context_extras` exports `context_extras["edge_ratio_scoring"]` and
  `engine/advisory.py::evaluate` scores it (`_scoring_edge_ratio`; NaN on a synthetic
  bar). The `api/metrics_api.py` per-module breakdown has no ledger and keeps NaN.
* **MetaLabeler:** sees the same value at inference through the live row
  (`edge_ratio` in `ml/meta_bootstrap.py::LIVE_ROW_FEATURE_WHITELIST`).
* **Parity tests:** `tests/test_strategy_eval_scoring_path_parity.py` (seeded ledger,
  advisory vs pipeline and fallback vs vectorized), `tests/test_live_queue_scoring_parity_phase1.py`,
  `tests/test_daemon_advisory_shadow_equivalence.py` (the real daemon overlay path).

**Verify the GARCH test passes:**
```bash
.venv/bin/python3 -m pytest tests/test_quantitative_models.py -k garch -v
```

---

## Empirical Notes

- The 0.40 annualised vol threshold corresponds roughly to a stock with daily moves of
  ~2.5%; at that level GJR-GARCH estimates frequently carry a fat-tail multiplier that
  makes standard option pricing dangerous without IV adjustment.
- The `edge_ratio` threshold of 1.2 (20% above break-even) corresponds to a payoff
  ratio that, at a 50% win rate, produces a Kelly fraction of about 0.10 — meaningful
  but not dominant.

---

## Options Premium Context

For options-selling strategies the GJR-GARCH vol is also the denominator of the
Volatility Risk Premium (VRP = realized_vol / implied_vol). The `edge_garch` signal
firing negatively (extreme GARCH vol) should correlate with a high IVR reading that
redirects the options engine toward debit strategies (hedged plays) rather than
premium-selling (naked short vol). See `docs/signals/news_catalyst.md` for the IVR gate.

---

## Backtest Validation (`garch_vol_target`, 2026-07 / 2026-08)

The `STRATEGY_REGISTRY` proxy for this module — `garch_vol_target`, covering the
GARCH-veto half only — originally failed the MaxDD gate at 34.3% (>30%). Fixed 2026-07
by layering a de-risking trigger on top of the existing vol-target sizing: pure
vol-targeting alone still eats the front of a calm-but-declining move before the EWMA
vol forecast catches up.

| Metric | Before (2026-07) | After (2026-07) | Gate |
|---|---|---|---|
| Sharpe | 0.776 | 0.767 | > 0.50 ✅ |
| PBO | 0.444 | 0.422 | < 0.50 ✅ |
| DSR | 1.000 (shortcut) | 1.000 (shortcut) | > 0.95 ✅ |
| MaxDD | 34.3% | **18.8%** | < 30% ✅ (was FAIL) |
| `deployable` | False | **True** | |

See [PR #310](https://github.com/kevinmarko/Stockpy/pull/310) and
[`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md) for the
full 12-strategy series this fix was part of.

### 2026-08 addendum: `VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED` re-validation

`garch_vol_target` is a single-variant adapter (`n_trials=1`), so the `DSR = 1.000`
above is the legacy shortcut value (`deflated_sharpe_ratio` never ran its real
computation for `n_trials<=1`), not a genuinely computed result. Re-run under
`settings.VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED=True` (same
2005-01-01–2024-12-31 window, real network-backed data) to close the gap left when
that flag was enabled operator-side on 2026-08-14 with no follow-up validation:

| Metric | Before (flag off) | After (flag on) | Gate |
|---|---|---|---|
| Sharpe | 0.767 | 0.767 | > 0.50 ✅ (unchanged) |
| PBO | 0.422 | 0.422 | < 0.50 ✅ (unchanged) |
| DSR | 1.000 (shortcut) | **0.999656** (real) | > 0.95 ✅ |
| MaxDD | 18.8% | 18.8% | < 30% ✅ (unchanged) |
| `deployable` | True | **True** (unchanged) | |

A forward check through 2026-08-01 (~19 months more live data) gives DSR=0.9998509,
the same conclusion. See
[`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md)'s
2026-08-17 entry for the full 5-strategy re-validation and methodology.


### 2026-08-18 Full Validation Run (`garch_vol_target`, rebased onto `main`)

| Metric | Result |
|---|---|
| **Sharpe Ratio (net)** | 0.7821 |
| **PBO** | 0.2889 |
| **DSR** | 0.9997 |
| **Max Drawdown** | 13.64% |
| **Deployable** | ✅ True |

### 2026-12-18 re-run (window now ends 2026-12-18)

Run: `python -m scripts.refresh_validations --strategies aroon_trend,coppock_momentum,garch_vol_target,macd_trend,relative_strength_xsec,rsi14_extremes,rsi2_mean_reversion --workers 2 --json`, on the operator's Mac at main `6f6b10f7`, 2026-12-18 21:36-21:38 ET (FMP bulk hours, no `--force`). The 2026-12-12 run ended this strategy's window at 2026-12-04 because the FMP bar store served a phantom Sunday bar (2026-12-06), which left SPY blank on that date; #1709 (bar store never serves weekend/holiday bars) fixed it, and the equity curve now ends 2026-12-18.

| Metric | Value | Gate |
|---|---|---|
| Sharpe | 0.737 | > 0.50 ✅ |
| PBO | 0.289 | < 0.50 ✅ |
| DSR | 0.999 | > 0.95 ✅ |
| MaxDD | 13.2% | < 30% ✅ |
| `deployable` | True | |

Verdict unchanged (deployable). Source: `reports/garch_vol_target_validation_summary.json` (equity curve last point 2026-12-18) and `docs/VALIDATION_STRATEGY_FIX_LOG.md`, 2026-12-18 entry.

## Module paper sleeve (`module/edge_garch`)

The module is mostly a risk penalty: it is positive only for an edge ratio >= 1.2 without extreme GARCH volatility (live 2026-11-30: 0 positive, 83 zero, 44 negative of 127). Its sleeve is not forced to trade: it buys only such positive names. Since 2026-11-30 its skip reason says so (`EdgeGarchSignal.sleeve_note`, appended to "no positive score this session (N scored: z zero, n negative)").
