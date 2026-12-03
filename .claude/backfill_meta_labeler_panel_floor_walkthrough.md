# Walkthrough: backfill meta-labeler panel floor (r19-05)

**Problem.** The forecast-backfill trainer fit, pickled and (via step 7) registered meta-labelers
from whatever symbols survived, gated only by `len(clean_df) < 30`.

**Change.**
1. `ml/meta_panel_floor.py` holds `MIN_PANEL_COVERAGE` (0.80), `MIN_CROSS_SECTIONAL_NAMES` (8),
   `CROSS_SECTIONAL_SIGNAL_IDS` and the pure `panel_refusal_reason`. `scripts/train_meta_labelers.py`
   re-exports them and its `_panel_refusal_reason` is a thin wrapper (#1637's tests are unchanged).
2. `ml/forecast_backfill.py`: step 1 snapshots `_requested_tickers` before removing unserved tickers;
   `_build_training_set` applies the floor to the combo's distinct surviving tickers right after the
   `< 30` check. A refusal logs one WARNING, records `thin_panel:<reason>` through `_mark_eligibility`
   and returns None, so nothing downstream (fit, pickle, inference, registration) runs for the combo.

**Decision to review.** Only `cross_sectional_momentum` gets the 8-name rule. `sector_quality_rank`
overrides `pre_compute` too, but ranks within sector peer groups under its own `MIN_SECTOR_SIZE = 5`;
extending 8 names to it would also contradict the existing 6-name SNEQR end-to-end test. One-line change
(`CROSS_SECTIONAL_SIGNAL_IDS`) if the operator wants it wider.

**Not changed.** No setting, no default, no sizing/aggregator code, `_is_deployable` untouched.
