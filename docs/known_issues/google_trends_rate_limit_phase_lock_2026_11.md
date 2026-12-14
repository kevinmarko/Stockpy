# Google Trends: rate-limited terms starved every day, and stale ASVI shown as current (2026-11)

**Status:** Fixed and verified live. Merged as PR #1215 (`e163403`, 2026-11-20) and running on the
operator's daemon since the first pass after the merge (11-20 14:23 UTC). That pass started with
exactly the six terms that had been rate-limited that morning. The 7-day check (2026-11-30, below)
shows the phase lock is gone. It also found a separate capacity limit, recorded under
[Capacity limit found during verification](#capacity-limit-found-during-verification-2026-11-30).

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

## Verification results

### First day (2026-11-21, live DB)

- GS was blocked at 12:25 UTC, retried at 12:46 and completed at 13:46, about 1 h 21 m later. The old
  rule would have retried it on 11-22 at 12:25. NTDOY and PK (blocked 11-20 morning) completed the same
  afternoon.
- The six terms blocked on 11-20 (SYF, ARR, CGBD, DEI, NTDOY, PK) all completed on 11-21 except CGBD;
  that day's blocks fell on GS and SRET instead.

### Seven days (2026-11-23 .. 11-30, run by the operator with the query above, extended)

**The phase lock is gone.** The terms that failed on each day:

| Day | Failed batches | Terms |
|---|---|---|
| 11-23 | 19 | REFI, CRAC, WFC, ARR, RWT |
| 11-24 | 8 | RWT, FIX, MA |
| 11-25 | 17 | MA, REFI, PBF, DEI, SRET, PSX |
| 11-26 | 21 | MSGR, AM, MFA, CVX, LLY, MUFG, MS |
| 11-27 | 15 | MS, WMT, MPC, V, VZ, MFIN, TLN |
| 11-28 | 25 | WFC, ARR, SDIV, KNSL, CPAY, QUIT, MSGR, AM |
| 11-29 | 29 | MFA, ASND, APP, WMK, JNJ, CRAI, UNH, NVDA, REFI |
| 11-30 | 16 | REFI, CSCO, MAYS, REPX, QCOM |

The set changes every day. REFI shows up most often (8 failed batches), but it also completed 4
times, the most of any term. Every term with history completed at least once in the 7 days, so no
term is starved.

Some terms show `max_gap_h` of 550–1,093 h (AXON, C, MUFG, QCOM, BAC and others). That is not
starvation. Their previous complete batch is weeks old, from before they re-entered the tracked
universe, and their `hours_since_ok` (1.5–60 h) shows they are on the normal rotation now.

## Capacity limit found during verification (2026-11-30)

**The universe outgrew Google's limit.** The tracked Trends universe grew from about 32 terms
(2026-11-21) to about 109 (2026-11-30). Google still allows roughly the same number of requests a
day. The 7 days produced about 253 complete batches, about 36 terms a day (about 216 requests at 6
windows each). At 109 terms that is one full rotation about every 3 days.

**Effect.** Most terms had `ok7` = 2–3 and `max_gap_h` of 57–68 h. The staleness limit is
2 × `GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS` = 48 h, so a typical term's dashboard ASVI is NaN for part
of each cycle. The NaN is correct, not a bug (the honesty rule from this fix), but it is NaN more often
than the old 32-term universe made it. On 11-30 LFUS (88.7 h), QCOM (59.5 h), UPBD (102.9 h), and BAC,
KNSL, ONC and PSX (about 48 h) were over the limit.

**Low-volume terms never complete.** AGLT, MSGK, VABK and VSXY (2 partial batches each, 0 complete),
and earlier CGBD and UPBD, are low-search-volume tickers: a 90-day window typically has only 1–3
non-zero days. Google returns an empty response for a window with no data, the client logs "returned
empty data", and the batch is partial. A partial batch is never stitched, so these terms have no
current series. That is honest, but each attempt still spends Google requests.

**Options** (operator decision, 2026-11-30):

- **A. Incremental refresh (chosen; built 2026-12, off by default).** A routine refresh downloads only
  the newest 90-day window and splices it onto the stored series; a full 6-window download runs per
  term every 7–14 days (staggered). The operator turns it on with
  `GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED=true` and a daemon restart. Plan:
  [`.claude/google_trends_incremental_refresh_implementation_plan.md`](../../.claude/google_trends_incremental_refresh_implementation_plan.md);
  walkthrough: [`.claude/google_trends_incremental_refresh_walkthrough.md`](../../.claude/google_trends_incremental_refresh_walkthrough.md).
- **B. Stopgap setting.** `GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS=72` matches the schedule to today's
  capacity and moves the staleness limit to 144 h.
- **C. Trim the Trends universe.** Leave out terms that never complete.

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

## Addendum 2026-12-01: weekly cadence, spread evenly

Live evidence: about 233 tracked terms, 43-97 download batches a day, Google answering 429 every cycle with
the cooldown opening each time. The operator asked for each term about once a week, spread over the week.

- `GOOGLE_TRENDS_REFRESH_INTERVAL_HOURS` default 24 -> 168. Staleness (`2 x interval`) is now 14 days.
- `_google_trends_due_terms` takes `hourly_cap` / `started_last_hour`: at most
  `ceil(universe / interval_hours) + 1` terms start in a rolling hour (3 an hour for 233 terms on 168 h),
  `started_last_hour` counted from `trends_download_batches` (`TrendsStore.count_batches_since`), so a restart
  keeps the pacing. The cap also bounds rate-limited terms: they stay due at once and still go first, but no
  longer retry in a burst. `GOOGLE_TRENDS_MAX_TERMS_PER_PASS` stays an upper bound; interval 0 is uncapped.
  If the hourly count cannot be read the pass is skipped (fail closed).
- `maybe_refresh_google_trends` runs once per timer wake, i.e. once per orchestrator cycle (hourly by default;
  also while a long cycle is in flight), so the hourly cap is also about the per-pass count.
- `GOOGLE_TRENDS_FULL_REFRESH_DAYS` stays 14: with a 7-day interval a term's full-download period (7-14 days)
  is not shorter than the interval, so the incremental path (when enabled; the flag is still off) refreshes
  incrementally between full downloads. Never set it below the interval in days.
- Tests: `tests/test_spread_refresh_trends_weekly.py`.


## Addendum 2026-12-12: refresh switched off 12-04 .. 12-12, incremental refresh check

Checked on the live DB and log (2026-12-12):

- **Incremental refresh works.** It was turned on (`GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED=true` in the
  live `.env`) on 2026-12-01. That day: 58 incremental batches complete, 3 failed, all three on the
  rate-limit cooldown (CTY twice, AXP), which retries incrementally by design. No splice failures. The
  scale factor `f` ranged 0.18-6.77 across terms, which is expected: each stored series keeps the scale
  of its own first window, and the latest ASVI does not depend on `f`.
- **12-02 .. 12-04 were all full downloads, as intended.** The universe grew from about 109 to about 273
  terms, and new terms have no stored series yet, so they need a full download first.
- **No Trends downloads after 2026-12-04 10:24 ET (AEM).** The live `.env` has
  `GOOGLE_TRENDS_ENABLED=false`, and `PYTRENDS_ENABLED=false` (the per-cycle attention overlay).
  Nothing records who changed them or why; that morning Google returned 429 on almost every request from
  both callers, so they were most likely switched off to stop the 429s. The daemon logs nothing while the
  flag is off (`maybe_refresh_google_trends` returns first), so the gap only shows up in
  `trends_download_batches`. With a timer interval set (the live daemon runs `interval=3600`) the
  hourly wake re-reads the flag, so turning it back on needs no restart; a daemon with interval 0 and
  every timer-thread flag off decides at start-up and does need one.
- **Effect.** Terms last refreshed 11-29 .. 12-04 pass the 14-day staleness limit from about 12-13, after
  which their dashboard `Google_Trends_ASVI` is NaN (display only; nothing trades on it). The series
  stored before the pause have a matching gap in their batch history; the next full download (7-14 days
  per term) fills the daily values back in.
- **Turning it back on** (with the weekly cadence, the 3-an-hour cap, incremental downloads at 1 request
  each and the pytrends overlay still off) is a few requests an hour against Google's budget of about 216
  a day. If 429s return, the cooldown stops each pass by itself.
- **Re-enabled 2026-12-12 07:58 ET** through the runtime-flags store (`GOOGLE_TRENDS_ENABLED=true`,
  `runtime_flags_writer.write_override`; the `.env` line still says `false`, and the store wins). The
  daemon was restarted at 07:59 ET; its first pass downloaded NVMI, AEP and AJG (3 = the hourly cap),
  all complete with no 429. They were full downloads because the three had never been downloaded:
  never-tried terms sort first, then the overdue terms, which take the incremental path.

## Addendum 2026-12-14: review fixes

A code review of the Trends refresh (speed, bugs, improvements) found 14 issues; all were fixed in one PR
(plan: `.claude/google_trends_review_fixes_implementation_plan.md`, walkthrough:
`.claude/google_trends_review_fixes_walkthrough.md`). The ones that change behavior:

- **A 429 is not retried.** It opens the client's cooldown at once and stops the pass; windows already
  fetched are kept as a PARTIAL batch. Before, the client retried after 5 s and 10 s outside the shared
  pacing, which kept asking a server that had just said to slow down. Timeouts, connection errors and
  5xx still retry, capped at 5 tries and 60 s per sleep, each through `wait_for_request_slot()`.
- **A client that cannot be built opens the cooldown** and stops the pass (recorded as a rate-limit
  failure, so the term stays due). One client is built per pass and shared by its terms; its cookie
  GET is paced.
- **Failed splices and stored-series read errors retry next pass**, not a whole interval (168 h) later,
  which had let a term run past the 14-day staleness limit. The stored series is read strictly before
  the fetch, so a DB error costs Google nothing.
- **One transaction per batch.** The batch row, its raw windows and the replacement stitched series
  commit together; a prune error is logged, never recorded as a failed attempt.
- **Degenerate seams near the end fail the batch.** A full stitch whose zero-volume overlap falls inside
  the latest ASVI's 12-week baseline (85 days) raises `DegenerateSeamError` instead of joining at a
  made-up scale.
- **Cheaper idle wakes.** The hourly cap is checked against the last pass's universe size before the
  universe is built, and the interval-overrun poll starts the Trends pass at most once an hour instead of
  every 5 s.
- **Reads.** The dashboard ASVI step and the terms view read every term's series in one query
  (`get_stitched_rows_bulk`) and compute ASVI over the last 85 rows only; batch reads use the index;
  staleness has a 48 h floor when the interval setting is bad; prune keeps the full batch that newer
  incremental batches were spliced onto.
- **Default changed:** `GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED` now defaults to `true` (the live
  `.env` already had it on).
