# Signals sweep follow-ups: non-finite inputs — walkthrough

Asked by the coordinating session after #1460 merged: send the all-NaT correction and do any remaining
follow-ups as one small draft PR. The correction could not be sent (trusted-device refusal); it is in
the session report for the operator to forward.

## What was left, and what this PR does
Re-reading #1460's code for the same bug class (a non-finite value treated as measured) found three:
`_zscore_winsorize` kept ±inf (one inf cell -> NaN z-scores for every ticker), an inf market cap
bypassed the unknown bucket, and `_score_authority(+inf)` = 1.0. All three now treat ±inf as missing.
Latent: producers already filter with `_finite_or_none` (only `low_vol_score` checks `isnan` alone).

## Left alone (need an operator decision or a trigger)
Sweep P5 (vectorized hard gate on placeholder meta-label proba), P7 (lgbm 0.5 rank when not
deployable), P8 (sentiment_index renormalisation changes the index scale), and #1460's P3 choice
(score unknown-cap names on the non-size factors).

## Verification
- `tests/test_signals_sweep_nonfinite_followups.py`: 17 tests, 11 fail on main (6 invariant guards).
- Fixture sha256 equal on main @ b2406cd2 and the branch (aggregate `58322474…`; main's own value
  moved from #1460's `e8d89f4b…` through later merges, not this one).
