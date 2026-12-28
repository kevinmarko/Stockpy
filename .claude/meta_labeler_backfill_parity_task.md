# Meta-labelers: live formulas in the backfill trainer: task tracker

- [x] Failing tests first (`tests/test_meta_labeler_backfill_parity.py`)
- [x] Rebased onto PR 1826, which landed the missing-input half; its code kept
- [x] `RSI_2`, and RSI of a flat price, stay NaN when unmeasured
- [x] Backfill RSI is the live Wilder RSI
- [x] Features that cannot match live removed (`GARCH_Vol`, price levels, `Vol_Ratio`)
- [x] Models trained on other formulas or windows are refused
- [x] Decisions identical before/after with no model registered
- [x] Independent reviews, findings closed (fixed, or listed as known limits in the walkthrough)

Not in scope: retraining, `ml/registry.yaml`.
