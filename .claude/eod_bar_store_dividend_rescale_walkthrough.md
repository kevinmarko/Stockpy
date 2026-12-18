# Walkthrough: dividend-rescale shadow (phase 1)

## What changed
- **`data/eod_rescale_shadow.py` (new).** Pure functions that predict a symbol's refetched dividend-adjusted
  history from rows already on disk, then score the prediction against the real refetch. Estimators:
  - **E1:** rescales the rounded adjusted prices.
  - **E2:** rebuilds from the as-traded bars, per constant-factor segment.
  - **E2_oracle_r:** E2 with the factor fitted on the refetch. Diagnostic only; it can't run live.
- **`data/eod_bar_store.py`.**
  - `_top_up` calls `_rescale_shadow_predict` before a top-up full refetch of `dividend-adjusted`, and
    `_rescale_shadow_record` after it.
  - Both are wrapped in try/except and only read rows. The record step adds rows to the new
    `eod_rescale_shadow` table.
  - New CLI `rescale-shadow-report`, read-only (`mode=ro`).
  - `RESCALE_SHADOW_ENABLED = True`.
- **Docs:** FMP_INTEGRATION §29, data-layer.md, testing.md.

## Why it is safe
- The test `test_the_shadow_changes_no_stored_row_coverage_or_fetch` runs the same rescale with the shadow on and
  off. Stored bars, coverage records and the FMP request windows are identical in both runs.
- `test_a_failing_shadow_never_stops_the_refetch` makes `predict` raise. The refetch still lands and a warning
  is logged.

## Finding so far (synthetic, model-exact data)
- E1 and E2 do not reproduce exactly.
- The oracle also misses some bars by a cent. Cent rounding leaves each old segment's factor uncertain to about
  1e-5, which flips a cent on some bars.
- If the live events agree, a reliable local rescale needs the exact dividend amounts (FMP `/dividends`, about
  20 KB a symbol against about 290 KB for the bars). That would be a new, separately planned FMP call.

## Verification
- `tests/test_eod_rescale_shadow.py`: 12 passed.
- Bar-store family plus repo guards: 554 passed.
- Quick local-ci: see the PR.
