# Plan: stop a backtest from earning prices with no volume (NOT BUILT, needs the operator's review)

Problem: `docs/known_issues/thin_volume_bars_forecast_direction_2026_12.md`.

## Proposal

1. A shared, lookahead-free eligibility mask: a name can be held on day t only if the median dollar volume of the 20
   sessions ending t-1 is at least a floor. Missing or zero volume means not eligible (fail closed).
2. Apply it first to `_build_forecast_direction_adapter`. Then check the other adapters that rank a wide symbol list
   (signal replay, `lgbm_ranker`, cross-sectional momentum) and apply the same mask where they can hold thin names.
3. Read volume from the bar store's `non-split-adjusted` variant: the dividend-adjusted history has missing volume
   (`docs/known_issues/batch_review_18_fixes_2026_12.md`, br001).
4. Report skew and kurtosis beside each verdict, so a lopsided result is visible without opening the files.

## The one choice to make before any result is seen

The floor. It is a research setting, not something to tune until a strategy passes. Suggested: $1,000,000 median
dollar volume. For scale, SEZL's 2023-08-17 close had about $93,000 behind it (6,900 shares at 13.51) and none the day
before.

## Tests and checks

- Perturbation test: changing volume or price on and after day t leaves the mask up to t identical.
- A name with no volume is never held; a liquid name's returns are bit-identical to before.
- Re-run every changed adapter and record each verdict before and after, in `docs/VALIDATION_STRATEGY_FIX_LOG.md`.
- Docs: the known-issue write-up, `docs/signals/forecast_alignment.md`, the fix log.
