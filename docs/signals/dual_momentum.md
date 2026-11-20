# Dual Momentum overlay (`allocators/dual_momentum.py`)

**Not a `SignalModule`.** A portfolio-level overlay run by `pipeline/production_steps.py::StrategyEvalStep`
when `settings.USE_DUAL_MOMENTUM_OVERLAY` is on (default off). It has no `SIGNAL_WEIGHTS` entry and adds
nothing to `Score`.

## Reference
Gary Antonacci, *Dual Momentum Investing* (2014). Proxies: `DUAL_MOMENTUM_RISKY_ASSETS` (default SPY, VEU)
and `DUAL_MOMENTUM_SAFE_ASSET` (default BIL). About 252 daily bars per proxy are needed.

## Logic
1. **Absolute momentum.** If the best risky 12-month return is at or below the safe asset's 12-month
   return, the decision is the safe asset.
2. **Relative momentum.** Otherwise 100% to the risky asset with the higher 12-month return.

Returns are `(P_t - P_{t-252}) / P_{t-252}` on closes through `as_of_date - 1 business day` (lookahead-free;
`tests/test_dual_momentum.py::test_no_lookahead_leakage`).

## Inputs
The pipeline passes `price_data=ctx.tech_raw`, which holds the universe plus `BENCHMARK_SYMBOLS` (SPY)
only. Every proxy missing from `price_data` is fetched through `_provider_daily_bars`
(`data.market_data.get_provider().get_daily_bars_between`, FMP first, yfinance as its logged fallback).
Each ticker's fetch is isolated.

## Outcomes (`decide_detailed()` -> `DualMomentumDecision`)
| Outcome | `available` | `allocation` | `reason` | Pipeline effect |
|---|---|---|---|---|
| Relative winner | True | `{winner: 1.0}` | `relative_momentum_winner` | `DualMomentum_Signal = winner` |
| Absolute momentum negative | True | `{safe: 1.0}` | `absolute_momentum_negative` | Risky assets' `Kelly Target` set to 0.0; `DualMomentum_Signal = safe` |
| Safe asset's 12M return missing | False | `{}` | names the missing tickers | No Kelly zeroing; `DualMomentum_Signal = "unavailable"`; `context_extras["dual_momentum_unavailable"]` |
| Any risky asset's 12M return missing | False | `{}` | names the missing tickers | Same as above |
| Overlay raised | n/a | n/a | n/a | `DualMomentum_Signal = "N/A"` |

`decide()` returns the allocation alone (an empty dict when unavailable). Every proxy's return is required:
this is a deliberate all-or-nothing gate, not a graduated degrade, because the rule is a comparison. With one
risky asset missing, comparing the other alone could choose the safe asset and zero the Kelly Target of BOTH
risky assets on data that never looked at the missing one.

`main_orchestrator._probe_weight_for_row` withholds the cold-start probe from risky assets only on the real
safe-asset signal, never on `"unavailable"`.

## Failure modes
- **Missing proxies (fixed 2026-11).** VEU and BIL were never in `tech_raw` and the provider branch was
  skipped whenever `price_data` was given, so only SPY qualified and the allocator returned `{BIL: 1.0}`
  ("insufficient price data; defaulting to safe asset"). That was a fabricated defensive decision,
  indistinguishable from the real one, and the rule also read a missing T-bill return as 0.0%. See
  `docs/known_issues/bar_staleness_and_dual_momentum_bil_2026_11.md`.
- **Backtest warm-up.** `backtest()` holds no position (and emits no row) until the first available
  decision; an unavailable month later keeps the last real allocation. It used to start in BIL.

## Backtest Validation
No `STRATEGY_REGISTRY` entry and no deployability-gate run. `tests/test_validation_dual_momentum.py` is a
synthetic-regime walk-forward check only (bull, bear, regime switch, determinism, and no fabricated BIL
months without safe-asset data). It is not evidence of live edge.

## Tests
`tests/test_dual_momentum.py`, `tests/test_validation_dual_momentum.py`,
`tests/test_fmp_first_feature_paths.py::TestDualMomentumUsesProvider`.
