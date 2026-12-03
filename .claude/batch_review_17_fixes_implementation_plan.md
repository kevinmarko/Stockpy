# Batch review 17 fixes: implementation plan (2026-12-03)

Reviewed set: #1621, #1626, #1627, #1624, #1628, #1567, #1631. Nine findings (br001-br009); br004 and
br005 are not bugs, br009 stays open, six are fixed. All fixes are stricter or more honest; no gate loosens,
so no operator decision was needed. Each code fix gets a test that fails on `origin/main` (cd54cc3f) first.

## Fixes
1. br001: `l1_vix_hold_reason` measures VIX staleness as of the signal day, like `lab_books.managed_exposure`.
2. br002: `build_execution_queue` logs one WARNING per cycle naming held symbols held for a non-live price.
3. br003: `_strip_repo_tombstones` on every `load_registry` return path.
4. br006: `prune_l7_event_caches` (newest 3, 7-day window, exact pattern, never raises, not in a dry run).
5. br007: a "dropped" restamp also NaNs per-share fields and empties the disk-cache dividend Series.
6. br008: doc sentence in `fundamentals_first_cycle_timeout_2026_12.md`.

## Not changed
Fetch behavior of L7 (rows reuse across nights is a follow-up), the 25% restamp guard (br009), the queue's
fail-closed hold itself.

## Documentation update step
`docs/known_issues/batch_review_17_fixes_2026_12.md` (new) and its README row, the
`fundamentals_first_cycle_timeout_2026_12.md` known issue, `.claude/fundamentals_first_cycle_fallback_walkthrough.md`
per-field table, the `data/fundamentals_fallback.py` module docstring, `docs/architecture/testing.md`.
CLAUDE.md is untouched: no rule, command or top-level fact changed.

## Verification
Targeted tests per touched module and their families, the batch-review doc parser test, the `.claude` naming
test, then `scripts/local_ci.py --profile quick` (runtime tier).
