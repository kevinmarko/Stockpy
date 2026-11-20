# Google Trends: retry rate-limited terms first + stale-series NaN on the dashboard ASVI — implementation plan

**Operator decision (2026-11-20):** "yes build the PR", after a read-only diagnosis of the live DB.
This is a bug fix (allowed under the feature freeze): no new setting, screen or data source.

## Problem (live DB, 2026-11-20)

- 264 of 278 failed batches since 2026-10-11 were `rate-limit cooldown`.
- The same terms failed every day: ARR, CGBD, NTDOY were 0-for-7, GS 0-for-6. PK and JPM managed
  1 success in 7 days.
- The dashboard `Google_Trends_ASVI` kept showing ARR's value from 2026-11-07 as if it were current.

## Root cause

- Google allows about 36 requests (about 6 terms at 6 windows each), then blocks for a few hours.
- `_google_trends_due_terms` made every attempted term wait the full interval, including one that was
  only rate-limited. Batches start about 30 s apart and each retry lands exactly one interval later,
  so the order repeats daily. The term in the "request that trips the limit" slot, or the "first
  request after a block" slot, fails every day: a phase lock.
- `_apply_google_trends_asvi` had no age check (the 2026-10 write-up listed this as "Still open").

## Changes

1. `data/trends_store.py`: `RATE_LIMIT_REASON` and `is_rate_limited_reason()`. `last_attempts()`
   gains `rate_limited`, judged from the latest attempt only.
2. `desktop/daemon_runtime.py`:
   - `_google_trends_due_terms`: a term whose latest attempt was rate-limited is due at once and
     goes first. Order: rate-limited, then never-attempted, then oldest attempt.
   - The batch reasons are built from the constant.
3. `data/trends_view.py`: `_stale_after_hours` becomes public `stale_after_hours`, so the dashboard
   and the viewer share one staleness rule.
4. `pipeline/production_steps.py::_apply_google_trends_asvi`: NaN for a term stitched more than
   `stale_after_hours()` ago, or whose age is unknown. Adds a keyword `now` for tests.

Not changed: no new setting. Cap 5 is a recommended `.env` change for the operator, with the
evidence in the write-up. Old untracked terms are not deleted; that is the operator's
data-retention call.

## Tests

- **Store:** `rate_limited` is read from the latest attempt only, for both reason forms.
- **Scheduler, pure:** a rate-limited term goes first and is due inside the interval; a term with
  no data still waits.
- **Scheduler, 3-day simulation:** run against a fake Google that blocks after 3 terms. It must
  starve terms under the old rule (checked) and starve none under the new one.
- **Daemon pass:** the cooldown test now pins "blocked term first on the next wake".
- **Dashboard ASVI:** covers fresh, exactly-at-limit, just-over-limit, 13 days old and unknown age.
- **Existing equality tests:** pass `now` explicitly.

## Documentation

- New `docs/known_issues/google_trends_rate_limit_phase_lock_2026_11.md`, indexed in
  `docs/known_issues/README.md`.
- `docs/known_issues/google_trends_stale_scale_and_partial_day_2026_10.md`: closes "Still open".
- `docs/signals/google_trends_asvi.md`: schedule and staleness text.
- `CLAUDE.md`: no change (no rule, command or top-level fact changed).

## Verification

- Targeted suites: `make local-ci` (PR profile), table in the PR.
- Live check, a week after restart: the query in the write-up. No tracked term should be 0-for-7.
