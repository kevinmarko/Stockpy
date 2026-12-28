# Signal Module Documentation

Each file in this directory documents one registered `SignalModule` from the `signals/`
package. Every entry covers: academic rationale, signal logic, failure modes, and the
empirical finding (or design choice) that justified its default weight.

The weighted sum of all active modules produces the `final_score` consumed by
`StrategyEngine.evaluate_security()`. Weights are in `settings.SIGNAL_WEIGHTS` and
can be overridden per-regime via `settings.REGIME_SIGNAL_WEIGHTS`.

See [`docs/architecture.md`](../architecture.md) for the full data-flow context.

---

## Module Index

The **Pilot** column cross-links to the `pilots/catalog.py` Pilot that packages this
module as a standalone, copyable strategy in the Pilots PWA (`webapp/`) — see
[`docs/plans/AUTOPILOT_PLAN.md`](../plans/AUTOPILOT_PLAN.md). **Backtest** is the honest join to a
`STRATEGY_REGISTRY` adapter (`scripts/refresh_validations.py`) that gives that Pilot a
real, PBO/DSR-gated performance curve; `—` means the module's inputs (macro DTO,
point-in-time fundamentals, point-in-time news, an external forecast target) can't be
honestly reconstructed from price/volume alone, so the Pilot stays curveless
(`validation_strategy_id=None`) rather than borrowing a fabricated backtest
(CONSTRAINT #4). A backtest existing does not guarantee `deployable=True` — several of
these honestly fail the PBO/DSR/Sharpe/MaxDD gate on real data; the gate is never
loosened to force a green check.

The **Backtest** column's parenthetical `deployable=` status reflects the 2026-07
strategy-validation-fixes series ([PR #310](https://github.com/kevinmarko/Stockpy/pull/310),
[#311](https://github.com/kevinmarko/Stockpy/pull/311),
[#314](https://github.com/kevinmarko/Stockpy/pull/314)); see
[`docs/VALIDATION_STRATEGY_FIX_LOG.md`](../VALIDATION_STRATEGY_FIX_LOG.md) for the full
rollup and each linked `docs/signals/<name>.md`'s own **Backtest Validation** section
for the before/after metrics and reasoning.

| Module | Weight | File | Description | Pilot | Backtest |
|--------|--------|------|--------------|-------|----------|
| [`macro_regime`](macro_regime.md) | 45.0 | `signals/macro_regime.py` | Rules-based macro regime gate (RISK ON / NEUTRAL / RECESSION / CREDIT EVENT) + sector rotation | Regime Navigator (`regime-navigator`) | — (macro DTO, not price-only) |
| [`edge_garch`](edge_garch.md) | 35.0 | `signals/edge_garch.py` | Mathematical edge ratio × GJR-GARCH tail-risk vol | Edge & Volatility (`edge-garch`) | `garch_vol_target` (covers the GARCH-veto half only; `deployable=True`) |
| [`dividend_quality`](dividend_quality.md) | 25.0 | `signals/dividend_quality.py` | Dividend sustainability (payout ratio gate) | Dividend Income (`dividend-income`) | `dividend_yield_edgar_pit` (real SEC EDGAR PIT backtest; `deployable=False` — data-coverage ceiling, see doc) |
| [`rsi_extremes`](rsi_extremes.md) | 20.0 | `signals/rsi_extremes.py` | RSI-14 overbought / oversold | RSI Reversal (`rsi-reversal`) | `rsi14_extremes` (`deployable=False` — genuinely weak net-of-cost edge, see doc) |
| [`graham_value`](graham_value.md) | 15.0 | `signals/graham_value.py` | Graham Number intrinsic value vs current price | Deep Value (`deep-value`) | `deep_value_edgar_pit` (real SEC EDGAR PIT backtest; `deployable=False` — data-coverage ceiling, see doc) |
| [`macd_momentum`](macd_momentum.md) | 15.0 | `signals/macd_momentum.py` | MACD crossover, gated by Aroon chop filter | MACD Trend (`macd-trend`, shared with `aroon_trend`) | `macd_trend` (`deployable=True`) |
| [`aroon_trend`](aroon_trend.md) | 15.0 | `signals/aroon_trend.py` | Aroon Oscillator trend direction + chop filter | MACD Trend (`macd-trend`, shared with `macd_momentum`) | `aroon_trend` (`deployable=True`) |
| [`timeseries_momentum`](timeseries_momentum.md) | 15.0 | `signals/timeseries_momentum.py` | Moskowitz/Ooi/Pedersen 12-month TSMOM with vol scaling | Trend Follower (`trend-following`) | `timeseries_momentum` (`deployable=True`, 2026-07 fix) |
| [`cross_sectional_momentum`](cross_sectional_momentum.md) | 15.0 | `signals/cross_sectional_momentum.py` | Jegadeesh-Titman 12−1M cross-sectional rank | Momentum Leaders (`cross-sectional-momentum`) | `cross_sectional_momentum` (`deployable=True`, 2026-07 fix) |
| [`multifactor`](multifactor.md) | 15.0 | `signals/multifactor.py` | Fama-French Value + Quality + Low-Vol + Size composite | Multifactor (`multifactor`) | `multifactor_lowvol_size` (Low-Vol + Size sleeve only — see `docs/signals/multifactor.md`; `deployable=True`, 2026-07 fix) |
| [`sector_quality_rank`](sector_quality_rank.md) | 15.0 | `signals/sector_quality_rank.py` | Sloan accrual quality + Novy-Marx gross profitability, ranked within sector (live SEC EDGAR inputs via `SNEQR_LIVE_QUALITY_FACTS_ENABLED`, default on since 2026-11-21; contributes 0.0 only if turned off; see doc's Live Inputs) | — | — |
| [`forecast_alignment`](forecast_alignment.md) | 10.0 | `signals/forecast_alignment.py` | ARIMA/MC/HW/Prophet ensemble directional consensus | Forecast Aligned (`forecast-aligned`) | — (external forecast target, not price-only) |
| [`relative_strength`](relative_strength.md) | 10.0 | `signals/relative_strength.py` | Stock return vs SPY 12-month excess return | Relative Strength (`relative-strength`) | `relative_strength_xsec` (`deployable=True`, 2026-07 fix) |
| [`sortino_drawdown`](sortino_drawdown.md) | 10.0 | `signals/sortino_drawdown.py` | Sortino Ratio quality reward + max drawdown penalty | Risk-Adjusted (`risk-adjusted`) | `sortino_drawdown` (`deployable=True`, 2026-07 fix) |
| [`rsi2_mean_reversion`](rsi2_mean_reversion.md) | 10.0 | `signals/rsi2_mean_reversion.py` | Connors RSI(2) long-only mean reversion (regime-gated) | Dip Buyer (`dip-buyer`) | `rsi2_mean_reversion` (`deployable=False` — genuinely weak net-of-cost edge, see doc) |
| [`news_catalyst`](news_catalyst.md) | 10.0 | `signals/news_catalyst.py` | FinBERT / lexicon headline sentiment (earnings-proximity + regime-gated) | News Catalyst (`news-catalyst`) | — (point-in-time news, not price-only) |
| [`vrp_premium_selling`](vrp_premium_selling.md) — **retired 2026-09 (step 3d'), unregistered** | — | `signals/vrp_premium_selling.py` | Volatility Risk Premium options-selling regime gate (True_IVR > 50, VRP > 2%, VIX < 30, no CREDIT EVENT) | Volatility Premium Seller (`vrp-premium-selling`) | `vrp_premium_selling` (real Iron Condor Black-Scholes sim; `deployable=False` — only 2 trade episodes in 21yr, one lost ~60%, see doc) |
| [`options_flow_sentiment`](options_flow_sentiment.md) — **retired 2026-09 (step 3d'), unregistered** | — | `signals/options_flow_sentiment.py` | Unusual options order flow (sweeps vs blocks) net directional sentiment overlay | Options Flow Sentiment (`options-flow-sentiment`) | — (point-in-time options flow, not price-only) |
| [`lgbm_ranker`](lgbm_ranker.md) | 0.10 | `signals/lgbm_ranker.py` | LightGBM cross-sectional rank (dormant — contributes 0.0 until a model is trained) | — (dormant; no Pilot until it passes the model DSR gate) | — |
| [`regime_multiplier`](regime_multiplier.md) | **0.0** | `signals/regime_multiplier.py` | HMM risk-on probability carried as Kelly-size scalar only | — (a sizing multiplier, not alpha — structurally can't back a Pilot) | — |

Also see the ensemble/blend Pilots, which combine several modules rather than joining
one: `Multifactor` above is single-module; `Balanced Blend` (`balanced-blend`, every
module at its default weight) has no single-module row here; `Value & Quality`
(`value-quality`, `graham_value` + `dividend_quality` + `multifactor`) is likewise a
curated multi-module blend, but its Pilot IS joined to a narrower honest proxy backtest
— `value_quality_edgar_pit` (Value(1/PB) + Quality(ROE+OpMargin) over the same EDGAR PIT
universe as `graham_value`/`dividend_quality` above, `deployable=False` — same
data-coverage ceiling class, see `docs/VALIDATION_STRATEGY_FIX_LOG.md`) — see
`pilots/catalog.py`.

---

## Score Contribution Summary

The maximum possible score contribution per module = `score × weight` where `score ∈ [-1, +1]`.
The `final_score` from `SignalAggregator.aggregate()` is the weighted sum of active modules'
contributions.

| Tier | Modules | Max |Δ| contribution |
|------|---------|---------------------|
| Dominant | macro_regime, edge_garch | ±45, ±35 pts |
| Strong | dividend_quality, rsi_extremes | ±25, ±20 pts |
| Supporting | graham_value, macd_momentum, aroon_trend, timeseries_momentum, cross_sectional_momentum, multifactor | ±15 pts each |
| Tiebreaker | forecast_alignment, relative_strength, sortino_drawdown, rsi2_mean_reversion, news_catalyst | ±10 pts each |
| Sizing-only | regime_multiplier | 0 pts (Kelly scalar) |

These are the static weights. The dynamic weighting below can scale them per module.

---

## Dynamic signal weighting (`signals/dynamic_weights.py`)

Every cycle the daemon works out a weight multiplier per module from two pieces of evidence and
records it in the state snapshot (`dynamic_signal_weights`). Whether it is applied depends on
`DYNAMIC_SIGNAL_WEIGHTS_MODE`:

| Mode | What happens |
|------|--------------|
| `off` | Nothing is computed or recorded. |
| `shadow` (default) | Computed, recorded and explained every cycle, **not applied**. Score, Action Signal and Score_Components are byte-identical to `off`. |
| `on` | The smoothed multipliers scale the regime-resolved weights. The operator flips this (typed confirmation; see `docs/RUNBOOK.md` §3.20). |

**Evidence.**
1. *Gate prior*: the latest deployability verdict of the module's validated strategy
   (`validation_runs`, `reports/` as fallback; mapping from `shared/live_weight_deployability.py`).
   Factor: deployable 1.0, failed 0.5, never validated or unknown 0.75. A module validated only
   inside a small blend Pilot (`macd_momentum`, `aroon_trend` via `macd_trend`) gets that verdict as
   a *proxy*, halfway toward 0.75.
2. *Live IC*: the daily cross-sectional Spearman correlation of the module's raw score with the
   forward 10-day return (`DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS`), over the last 120 matured days with a
   defined IC (`..._IC_WINDOW_DAYS`; undefined days are skipped, not counted), with a Newey-West t-statistic and `n_eff = days / horizon`. Factor:
   `1 + 0.5·clip(t/2, −1, 1)`. Used only once `n_eff ≥ 6`.

**Combination.** `m = λ·gate + (1−λ)·ic`, `λ = 6 / (6 + n_eff)`: the gate verdict is a prior that
fades as live evidence matures. Until then `m = gate`. Bounds `[0.25, 1.25]`
(`DYNAMIC_SIGNAL_WEIGHTS_MIN_MULTIPLIER`); a multiplier above 1.0 needs a mature, positive IC.
Smoothed with an EMA (alpha 0.3) that starts from 1.0, so a new vector ramps in over several days.
It is updated at most once per ET trading day. An `unknown` gate verdict never lifts a module above
its previous smoothed multiplier.

**Pinned at 1.0:** `macro_regime` (the same score for every symbol, so it has no cross-sectional
IC), `regime_multiplier` (weight 0, sizing only), disabled modules and weight-0 modules.

**No rescaling.** Total weight is not preserved. A downweighted module pulls every score toward 50,
so fewer names reach BUY (55) or STRONG BUY (75). This is the fail-closed direction, and the fixed
cut-offs keep their meaning.

**When evidence is missing.** If the validation DB returns nothing and no report is readable, the
score panel can't be read, or the closes are too thin (under 15 symbols) or stale (last bar older
than the previous trading day) while the panel has rows, the last good
vector is kept for up to 3 trading days (`stale`), then every multiplier goes to 1.0
(`unavailable`). A score is never computed from a fabricated multiplier.

**Scope limits.**
- The IC measures how well a module ranks names within the current universe. It does not measure
  the module's marginal value inside the blend.
- A standalone gate verdict is often driven by PBO. It is a weak prior, not proof of value in the
  blend.
- The point-in-time replay (`scripts/refresh_validations.py`, Workstream C) can test only the
  IC-driven schedule. The gate prior can't be replayed point-in-time. The replay also excludes
  `news_catalyst`, `lgbm_ranker`, `forecast_alignment` and `sector_quality_rank`.
- The raw score panel (`signal_module_scores_daily`) starts filling when this ships.
  `scripts/backfill_signal_score_panel.py` backs it out of the rotated snapshots (about 42 trading
  days on 2026-11-21), so every module's IC stays `immature` (n_eff ≤ 3.4) for several more weeks,
  and the decision is the gate prior alone until then.

### Sleeve vs IC cross-check (`signals/sleeve_ic_crosscheck.py`, read-only, 2026-11-25)

Two independent measurements say how good each module is, and the dynamic weights read both:

- **Sleeve return.** `ModuleSleeveStep` paper-trades each module's top-`MODULE_SLEEVE_TOP_K` names
  as sleeve `module/<name>`. The cross-check takes the mean `realized_pnl_pct` (expectancy) of
  the sleeve's trades that CLOSED in the window, and its excess over `module/control_random`.
- **Panel IC.** `module_ic_stats` above, on `signal_module_scores_daily` rows dated in the same
  window against `price_bars` closes, with the weights' own horizon
  (`DYNAMIC_SIGNAL_WEIGHTS_IC_HORIZON_DAYS`, 10) and cut-overs. Only days whose horizon has
  matured by the window end count.

Run it weekly:

```bash
python scripts/sleeve_ic_crosscheck.py            # last 4 weeks; --weeks N, --end DATE, --json
python scripts/paper_outcome_report.py --crosscheck   # the same table under the paper-outcome report
```

**How to read it.**
- `rank correlation` — Spearman of mean IC vs sleeve expectancy across the modules that have both.
  Near +1: the panel and the paper sleeves rank modules the same way, so the IC input to the
  weights is backed by paper results. Near 0 or negative: they disagree; neither input should be
  trusted blindly until you know why. It needs at least 4 comparable modules, else it says why.
- Per module: `sl_n` (measurable closes in the window), `sl_expect`, `excess` (vs the control),
  `ic_days` (defined daily ICs in the window) and `mean_ic`. A sleeve with fewer than 5 closes
  (the paper-outcomes minimum) or an IC with fewer than 5 defined days is `-` with a reason, and
  never enters the correlation or a flag.
- `flags`:
  - `ic_positive_sleeve_losing` — mean IC ≥ +0.03 but the sleeve's expectancy is negative. The
    module ranks names well, yet trading its top names loses. Look for contamination of the sleeve
    (fills, marks, a stale price, a sleeve that holds names it should not; the A2 class of bug) or
    a top-K that differs from the cross-section (the IC can come from the bottom of the ranking).
  - `ic_negative_sleeve_winning` — mean IC ≤ −0.03 but the sleeve wins. Often luck in a small
    sleeve, or a panel that no longer matches the score the sleeve trades (definition change, a
    write bug in the panel).
  - `rank_gap` — the module's percentile rank by IC and by sleeve differ by ≥ 0.5 (only with ≥ 4
    comparable modules).
- A flag is a prompt to investigate, not a verdict. With a 4-week window and a 10-day horizon the
  IC has n_eff ≈ 1–2 and a sleeve has a handful of trades, so noise alone can flag a module. A flag
  that persists for several weeks is the signal. The sleeve holds only the top K names while the IC
  ranks the whole universe, so the two can disagree for honest reasons.
- Nothing here changes weights, sizing or sleeve trading.

### Backtest Validation (`signal_replay_weighting_family`, 2026-11-21 runs 1 and 2: no measurable effect)

The point-in-time replay compares two books on one recombined per-module score panel (the blend's
equal-weight top-half, SPY-SMA200-gated book): `static` (the blend's renormalized `SIGNAL_WEIGHTS`)
and `dynamic_ic` (static weight x the EMA-smoothed multiplier, computed at each date from
`module_ic_stats(as_of=d)` only, with the engine's own `compute_weight_multipliers` and
`EMA_ALPHA`; shipped defaults, no tuning). **Criterion:** a paired circular block-bootstrap 95% CI
(20-day blocks, 5,000 resamples, fixed seed) on the daily return difference dynamic - static, net of
each book's measured turnover; each trial also has its own harness gate
(`signal_replay_weighting_static`, `signal_replay_weighting_dynamic_ic`). The family's own two-trial
PBO/DSR is not the criterion.

| Metric | `static` | `dynamic_ic` | Gate |
|---|---|---|---|
| Sharpe (net) | 0.863 | 0.858 | needs > 0.50 |
| PBO | 0.000 | 0.000 | < 0.50 |
| DSR | 0.99992 | 0.99991 | needs > 0.95 |
| MaxDD | 15.9% | 16.1% | < 30% |
| `deployable` | True | True | |

Run 1 (2026-11-21, `--start 2005-01-01 --workers 1`, replay 2007-01-04..2026-11-20, n = 5,003 days,
100 names, coverage 101/101 for all three entries). The harness Sharpe/PBO/DSR/MaxDD above use the
blend's registered flat turnover (0.06), so `static` reproduces `signal_replay_balanced_blend`.

**Paired difference (dynamic - static, net of each book's measured turnover; primary criterion):**
mean +0.0007%/yr, 95% CI [-0.40%, +0.42%]/yr, which includes zero. Net-of-measured-turnover Sharpe:
dynamic 0.591 vs static 0.595, difference -0.004 (95% CI [-0.038, +0.031]). Both books turn over about
17.8% a day, so the schedule adds no measurable trading. The secondary CI (flat registered turnover)
is the same picture: [-0.39%, +0.42%]/yr.

The family's own 2-trial result (PBO 0.578, `deployable=False`) is not the criterion. With two
near-identical trials PBO is close to a coin flip.

**Verdict: the IC-driven schedule neither helps nor hurts over 20 years.** No significant
underperformance and no significant outperformance. So this run gives **no reason to switch the mode
to `on`** for the IC part. The multipliers did move (most modules spend 30-45% of days below 0.95 or
above 1.05 of base), but the moves averaged out. The scheme stays in `shadow`.

**Run 1 used the engine's pre-review defaults** (IC window 60 days, an EMA started from the raw value,
undefined days counted in the window). The engine now defaults to a 120-day window over defined days,
an EMA seeded at 1.0, and a freshness check (PR #1261 review fixes).

**Run 2 (2026-11-21 10:26-11:22 ET, the current defaults: horizon 10, window 120, floor 0.25, cap 1.25,
EMA alpha 0.3; same span, n = 5,003, coverage 101/101) is the run that counts, and it confirms run 1.**

| Metric (run 2) | `static` | `dynamic_ic` | Gate |
|---|---|---|---|
| Sharpe (net) | 0.863 | 0.864 | needs > 0.50 |
| PBO | 0.000 | 0.000 | < 0.50 |
| DSR | 0.99992 | 0.99992 | needs > 0.95 |
| MaxDD | 15.9% | 16.0% | < 30% |
| `deployable` | True | True | |

Paired difference (dynamic - static, net of measured turnover): mean +0.06%/yr, 95% CI
[-0.41%, +0.54%]/yr, which includes zero. Net-of-measured-turnover Sharpe: dynamic 0.596 vs static
0.595, difference +0.001 (95% CI [-0.039, +0.042]). Mean daily turnover: static 17.8%, dynamic 18.0%.
Secondary CI (flat registered turnover): [-0.36%, +0.58%]/yr. The family's 2-trial PBO is 0.911
(`deployable=False`), again not the criterion: with two near-identical trials it is noise.

**Final verdict (both runs): the IC-driven schedule neither helps nor hurts.** The dynamic trial passes
the gate and shows no significant underperformance, so nothing blocks `on`; but there is no measured
benefit either, so this evidence gives no reason to flip. The scheme stays in `shadow`, and the flip
stays the operator's.

**Scope of what this can show:** the IC-driven schedule only. The gate prior cannot be replayed
point in time (the replay feeds a neutral gate, factor 1.0). The replay excludes `news_catalyst`,
`lgbm_ranker`, `forecast_alignment` and `sector_quality_rank`, so those modules' weights are neither
replayed nor re-weighted, and the universe is the blend's capped, survivorship-biased 100 names.

Code and contract: `docs/architecture/validation-and-signals.md` ("Dynamic signal weights").

---

## Weight versus influence (`scripts/signal_influence_report.py`)

A module's weight in `SIGNAL_WEIGHTS` is only a multiplier. What a module does to the composite depends on how much its raw score *varies across symbols within a session* (its ranking influence: `|weight| x sd`) and on its *average level* (a constant shift, `weight x mean`, which moves how many names clear a buy threshold without re-ranking any of them). A module with a large weight but a near-constant or always-0 score therefore has almost no ranking influence; a never-positive module is a pure penalty on every name. Run `python scripts/signal_influence_report.py --by-session` (read-only, from `signal_module_scores_daily`) to see nominal weight share, influence share, share of composite variance, % zero / missing / positive and the level shift side by side. Caveats: flat `SIGNAL_WEIGHTS` are used (regime and dynamic weights are not stored in the panel) and the composite is `sum(weight x raw)` without the aggregator'"'"'s 50 base, clamp, gates or coverage floor. Two spreads are shown: `sd` (within-session sd where the module is present) and `sd0` (the same with a missing score counted as 0, which is what the composite sees). `sd0` drives influence (`|weight| x sd0`), and the variance share is always the covariance decomposition `cov(w x raw_filled, C) / var(C)` on that same zero-filled contribution, so shares sum to 100%. A module that is constant where present but missing elsewhere therefore gets its real share (the present/missing split itself ranks names; note `constant where present: influence comes from missingness`). Only a module whose zero-filled series has no within-session variance (`sd0 < 1e-12`) reports share 0 and reason `constant`; one that cannot be measured is NaN.

---

## Related non-module docs

These docs live in this directory because they're closely related to signal
scoring, but each is explicitly **not** a registered `SignalModule` — none appears in
`settings.SIGNAL_WEIGHTS` or the module index table above — so they're listed
separately rather than mixed into it:

| Doc | What it covers | Why it's not a module |
|-----|-----------------|------------------------|
| [`pairs_trading.md`](pairs_trading.md) | Cointegrated pairs trading on log prices (recursive hedge ratio + half-life + spread z-score; needs 500 bars) | Standalone advisory analytics & backtestable strategy (`pairs_trading`), not per-ticker `SignalAggregator` scoring |
| [`etf_transmission.md`](etf_transmission.md) | *(Archived 2026-09, step 4d.)* ETF volatility-transmission — diagnostic columns (`ETF_Ownership_Pct`, `ETF_Comovement_R2`) plus an opt-in sizing derate and portfolio-covariance adjustment | Diagnostic/sizing-only; consumed by `sizing/position_sizer.py`, not `SignalAggregator` |
| [`sector_heat_factor.md`](sector_heat_factor.md) | GDELT-based per-sector article-volume/attention proxy | Dashboard feature column only, populated by `pipeline/production_steps.py` |
| [`sector_selection.md`](sector_selection.md) | Semantic related-sector-selection engine (`sector_selection_engine.py`) — a daily ranking pass powering the webapp's Sector Selection screen | A standalone orchestration engine with its own master switch (`settings.SECTOR_SELECTION_ENABLED`), not a per-ticker scoring contributor |
| [`dual_momentum.md`](dual_momentum.md) | Antonacci Dual Momentum overlay (`allocators/dual_momentum.py`): SPY/VEU vs BIL, zeroes risky assets' Kelly Target on a real safe-asset decision, "unavailable" when proxies lack data | Portfolio-level overlay in `StrategyEvalStep` behind `USE_DUAL_MOMENTUM_OVERLAY`, no `Score` contribution |
| [`google_trends_asvi.md`](google_trends_asvi.md) | Google Trends Overlapping Window Stitcher & ASVI Attention Engine (`data/trends_stitcher.py`) | Attention data ingestion, SVI scaling factor reconstruction, and sequence tensor preparation |


## Adding a New Signal Module

1. Create `signals/<name>.py` implementing `SignalModule` ABC.
2. Add `global_registry.register(<YourClass>())` at module bottom.
3. Add `import signals.<name>` to `signals/__init__.py`.
4. Add `"<name>": <default_weight>` to `settings.SIGNAL_WEIGHTS` default.
5. Add `{"header": "...", "key": "...", "format": "..."}` entries to `config.COLUMN_SCHEMA` for any new output columns.
6. Create `docs/signals/<name>.md` using the template structure of any existing file.
7. Update this index table.
8. Write tests in `tests/test_<name>.py` covering: score range, regime gate, NaN inputs, `pre_compute` (if two-phase).
9. Add a Gravity audit step in `Gravity AI Review Suite.py`.
