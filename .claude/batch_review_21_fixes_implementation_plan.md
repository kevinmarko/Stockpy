# Batch review 21 fixes: implementation plan

Scope: PRs #1646-#1651 (review 20's fix PR plus the five runtime merges after it), reviewed in-session by four
Sonnet reviewers against main 909cc406; every finding re-read by the lead on current main.

Fix (both minor, `data/sentiment_sources.py`):
1. br005: `_gdelt_claim_probe` re-checks `_gdelt_cooldown_until > time.monotonic()` under `_gdelt_throttle_lock`
   and refuses, closing the window between `_gdelt_in_cooldown()` and the claim.
2. br009: `GDELTVolumeSource.fetch_daily_counts` skips a timeline point with no value or a non-finite value
   (CONSTRAINT #4: missing volume is absent, never 0.0).

Close with reason: br001-br004, br006-br008, br010-br015 (see the known-issues doc).

Tests first: `tests/test_batch_review_21_fixes.py` (three fail on 909cc406, one guard passes on both).
Docs: `docs/known_issues/batch_review_21_fixes_2026_12.md` (footer raised=15 fixed=2 open=0) and a top README row.
No CLAUDE.md change. Defaults changed: none.
