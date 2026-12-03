# Batch review 21 fixes: walkthrough

## br005 — GDELT probe claim race
`_gdelt_get` called `_gdelt_in_cooldown()` and then `_gdelt_claim_probe()`, each under its own acquisition of
`_gdelt_throttle_lock`. Sequence: the cooldown expires; the probe (thread B) is in flight; thread A passes
`_gdelt_in_cooldown()`; B fails, `_gdelt_note_failure` re-opens the cooldown, B's `finally` releases the slot;
A's claim saw `until > 0` and no probe in flight, so it was admitted and sent a request into the fresh cooldown.
The claim now also refuses while `until > now`. One probe per expiry is unchanged.

## br009 — missing GDELT volume read as zero
`fetch_daily_counts` did `float(point.get("value", 0.0))`, so a point with no value counted as zero volume and a
NaN passed through to the day's sum. A point now needs a finite `value`; otherwise it is skipped like an
unparseable date.

## Verification
- `tests/test_batch_review_21_fixes.py` on 909cc406's `data/sentiment_sources.py`: 3 failed, 1 passed (the guard);
  on this branch: 4 passed.
- Targeted family (sentiment, GDELT limiter, sector heat lookahead, cache isolation, testing health, artifact
  naming): 322 passed.
