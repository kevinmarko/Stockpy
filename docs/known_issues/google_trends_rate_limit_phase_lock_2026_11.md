# Google Trends: rate-limited terms starved every day, and stale ASVI shown as current (2026-11)

**Status:** Fixed in code (2026-11-20), in PR #1215 (branch `claude/google-trends-svi-live-drw74r`). The live DB needs no
cleanup: on the first wake after a daemon restart, every term whose last attempt was rate-limited is
retried first.

## Symptom

Read-only queries against the live DB, 2026-11-20, 40 days after the 2026-10 batch rework
([`google_trends_stale_scale_and_partial_day_2026_10.md`](google_trends_stale_scale_and_partial_day_2026_10.md)):

- 278 failed batches, 264 with reason `rate-limit cooldown`.
- Of about 33 tracked terms, 23 completed in the last 2 days. The rest failed **on the same terms every
  day**:

| Term | Last 7 days | Last stored date |
|---|---|---|
| ARR, CGBD, NTDOY | 0 complete, 7 failed | 2026-11-07..11 |
| GS | 0 complete, 6 failed | 2026-11-07 |
| PK, JPM | 1 complete, 5–6 failed | 2026-11-16 |

- ARR was attempted at 03:19, 03:35, 03:41 and 04:25 UTC on four consecutive days, each time failing
  with `rate-limit cooldown`.
- The dashboard column `Google_Trends_ASVI` still showed ARR's ASVI, built from data last stored on
  2026-11-07, with nothing to mark it 13 days old.

## Root cause

1. **Google allows about 36 requests, then blocks for a few hours.** A term costs 6 requests (one per
   90-day window). On 2026-11-19 each hourly wake completed about 6 terms. The 7th tripped the limit,
   and the first request of the next one or two wakes failed too.
2. **A blocked term waited a full interval, and the order never changed.** `_google_trends_due_terms`
   treated every attempt the same way: a term is due once its last attempt is
   `GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS` old. That rule is right for a term Google has no data for,
   which should not crowd out the rest. A rate-limit failure is different: it says nothing about the
   term, only that the term was next in line when Google started blocking. The batches start about
   30 seconds apart and every term's next try is exactly one interval after its last, so the order
   repeated daily. Whatever sat in the "7th request" slot or the "first request after a block" slot
   today sat there again tomorrow (a **phase lock**).
3. **The dashboard ASVI had no age check** (listed as "Still open" in the 2026-10 write-up). Once a
   term stopped completing, its last value stayed on the dashboard as if current, against
   CONSTRAINT #4.

## Fix

- `data/trends_store.py`: `RATE_LIMIT_REASON = "rate-limit cooldown"` and `is_rate_limited_reason()`.
  The daemon builds both rate-limit reasons from the constant: `rate-limit cooldown` for a failed
  batch and `"<n> of <m> windows returned; rate-limit cooldown opened"` for a partial one.
  `TrendsStore.last_attempts()` adds `rate_limited` for each term's **latest** attempt. An older 429
  followed by a normal attempt is not rate-limited. Historical rows already use these strings, so the
  fix applies at once to the live terms that are stuck.
- `desktop/daemon_runtime.py::_google_trends_due_terms`: a term whose latest attempt was rate-limited is
  due at once, without waiting the interval, and goes first. The order is rate-limited, then
  never-attempted, then oldest attempt. A term Google has no data for still waits the full interval.
  While Google is still blocking, each wake spends its first request on that term and the pass stops,
  as before. So nothing is sent that wasn't before; the retry just goes to the term that was blocked.
- `pipeline/production_steps.py::_apply_google_trends_asvi`: a term whose stored series was stitched
  more than `data.trends_view.stale_after_hours()` ago (2 × refresh interval, 48 h by default) gets
  NaN, and the skipped terms are logged. This is the Search Attention screen's own staleness rule
  (the helper was made public for this). A term whose age cannot be read is NaN too. Nothing that
  scores or sizes trades reads this column; it is display-only.

## What the operator should expect after a restart

- The first wakes retry the stuck terms (ARR, CGBD, NTDOY, GS, …) before anything else.
- Dashboard ASVI shows NaN for terms that haven't refreshed in 2 days, including the ~95 old
  terms that left the tracked universe. The Search Attention screen is unchanged: it already
  flags those terms as stale.

**Recommended setting (operator's change, not part of this fix):** `GOOGLE_TRENDS_MAX_TERMS_PER_PASS=5`.
Five terms is about 30 requests per pass, under the ~36 at which Google started blocking. At one wake
per hour that is still capacity for about 120 terms a day, roughly 4× the current universe.

## Verification query (read-only, about a week after the restart)

```sql
-- every tracked term should have >= 1 complete batch per day; none should be 0-for-7
WITH cur AS (SELECT query_term FROM trends_download_batches GROUP BY query_term
             HAVING MAX(started_at) >= datetime('now','-2 day'))
SELECT b.query_term, SUM(b.status='complete') ok7, SUM(b.status='failed') fail7
FROM trends_download_batches b JOIN cur USING(query_term)
WHERE b.started_at >= datetime('now','-7 day')
GROUP BY b.query_term ORDER BY ok7;
```

## Still open (operator decision)

- About 125 terms that left the tracked universe (mostly old scan candidates) keep their frozen series in
  `stitched_google_trends`. They are labelled "not tracked" and stale on the Search Attention screen
  and are now NaN on the dashboard, so nothing is misleading. Whether to delete them is a data-retention
  choice, not a bug.

## Tests

- `tests/test_google_trends_daemon.py::test_rate_limit_no_longer_phase_locks_the_same_terms_every_day`
  simulates 3 days of hourly wakes against a fake Google that blocks after 3 terms. Under the old
  rule 4 of 12 terms never completed on any of the 3 days (checked by running the test against the
  old function); under the new rule every term completes every day.
- `test_due_terms_retries_a_rate_limited_term_first_without_waiting` and the updated
  `test_cooldown_stops_the_pass_and_leaves_the_rest_due` (the blocked term now goes first on the next wake).
- `tests/test_trends_store.py::test_last_attempts_flags_a_latest_attempt_cut_short_by_the_rate_limit` and
  `test_is_rate_limited_reason`.
- `tests/test_production_steps_google_trends.py::test_stale_series_yields_nan_not_its_old_value`
  (fresh, exactly-at-limit and just-over-limit stamps) and `test_unknown_age_yields_nan`.
