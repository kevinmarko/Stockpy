# Google Trends incremental refresh: walkthrough

Plan: `.claude/google_trends_incremental_refresh_implementation_plan.md` (approved 2026-11-30 with the
recommended answers: flag ships off, full re-download every 14 days at most, low-volume terms out of
scope). Background: `docs/known_issues/google_trends_rate_limit_phase_lock_2026_11.md`, section
"Capacity limit found during verification".

## The problem in numbers

A full refresh downloads a year as six overlapping 90-day windows, 6 requests. Google lets the daemon
finish about 36 full downloads a day. The tracked universe reached about 109 terms, so each term was
refreshed about every 3 days. That is past the 48 h staleness limit, so a typical term's dashboard
ASVI was NaN for part of every cycle.

## What changed

**`data/trends_stitcher.py`**
- New `GoogleTrendsStitcher.splice_newest_window(stored, window, *, min_overlap_days)`.
  - Rescales the new window by `f` from `get_scaling_metadata`, over the dates it shares with the
    stored series.
  - Keeps the stored days before the window unchanged and replaces the window's days with
    `window * f`.
  - The overlap is replaced, not averaged, so a daily splice does not keep rewriting the past.
  - Raises `ValueError` on an empty input, on fewer than `min_overlap_days` shared days, or on a
    zero-volume overlap. Unlike the full stitch's guard, it never passes `f = 1.0` through, which
    would silently join two scales.

**`data/trends_store.py`**
- **Batch kind.** `new_batch_id(kind)` and `batch_kind(batch_id)`: an incremental batch's id starts
  with `inc-`, and every other id, including all existing rows, is full.
- **Queries.**
  - `latest_batch(..., kind=)` filters by kind.
  - `last_full_completes()` gives each term's newest complete full download.
  - `complete_incremental_batches_since(term, since)` lists the splices since then.
- **`prune_raw_batches`** keeps `GOOGLE_TRENDS_RAW_RETENTION_BATCHES` complete batches of each kind
  separately. Counted together, two weeks of daily splices would have pruned the term's only full
  download.

**`desktop/daemon_runtime.py`**
- **`_google_trends_refresh_kind(...)`**, a pure function, picks incremental only when all of these
  hold; anything else is today's full download:
  - the flag is on;
  - the term has a complete full download younger than its own period;
  - the stored series reaches at least `GOOGLE_TRENDS_INCREMENTAL_MIN_OVERLAP_DAYS` into the newest
    window;
  - the term's latest attempt was not a failed splice.
- **`_google_trends_full_refresh_period(term, days)`**: each term's period is fixed between half of
  `GOOGLE_TRENDS_FULL_REFRESH_DAYS` and all of it, from a SHA-1 of the term.
- **`maybe_refresh_google_trends`**:
  - Chooses the kind per due term inside its own `try`. An error there means a full download, never
    a stopped pass.
  - An incremental term fetches only `[today - window_days, today]` through the same client, so the
    rate limiter, cooldown and partial-day handling are unchanged.
  - A successful splice is a complete batch. Its `reason` holds the splice metadata as JSON.
  - A splice that fails is a failed batch whose reason starts `incremental splice failed`, and the
    next download for that term is full.
  - Which terms are due, and the rate-limit-first rule, are unchanged.

**`settings.py`**
- New settings:
  - `GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED`, default `False`;
  - `GOOGLE_TRENDS_FULL_REFRESH_DAYS`, default 14;
  - `GOOGLE_TRENDS_INCREMENTAL_MIN_OVERLAP_DAYS`, default 30.
- With the flag off, every code path is the previous one. `test_flag_off_every_refresh_is_full` pins
  this.

**`data/trends_view.py`** (Search Attention API)
- `batch.kind` is added.
- New `incremental` block: splices since the last full download, the latest factor, overlap and
  window, and the earliest splice window.
- Raw windows and seams always come from the newest full download.
- `recompute_check` gains `scope`. After a splice it compares only the days before the earliest
  splice window (`before_first_splice`), since the splices replaced the newer days by design.

**Webapp** (`types.ts`, `mock.ts`, `TrendsAttention.tsx`)
- `TrendsBatch.kind`, `TrendsIncremental`, and `TrendsRecomputeCheck.scope` are added.
- The batch card reads `1/1 windows, incremental`.
- A blue notice explains the splices. Its window length comes from `svi.window_days`, not a literal.
- The mismatch warning names the scope.
- In the mock, AAL is the incremental fixture and the other terms have `incremental: null`.

## Why the splice cannot move the latest ASVI

`ASVI_t = ln(SVI_t) − ln(median(SVI_{t−84..t−1}))`. Day `t` and its whole 84-day baseline lie inside
the newest 90-day window, which is one Google request on one scale. A constant factor cancels:
`ln(f·x) − ln(median(f·y)) = ln(x) − ln(median(y))`. An error in `f` only shifts how older history
lines up on the chart. The next full download re-anchors it.
`test_latest_asvi_after_a_splice_equals_the_window_alone` pins this to 1e-9.

## Changes from the plan

1. **No `kind` column; the batch id carries the kind.** The plan added a nullable column with an
   `ALTER TABLE` migration. The Search Attention API and the pipeline's ASVI step open the DB
   **read-only** and cannot migrate. A viewer started before the daemon had migrated would have failed
   every batch query, because the ORM selects every mapped column. An `inc-` id prefix needs no
   migration and reads correctly on any DB.
2. **Full downloads are staggered per term.** The plan's fixed 14-day rule failed its own capacity
   simulation. Every term's first full download happens within the same few days, so all of them come
   due again together 14 days later, and that burst of 6-request downloads pushed gaps back to 72 h.
   Giving each term a fixed period between 7 and 14 days, from a hash of its name, spreads them out.
   Average requests per term per day rise from about 1.36 to about 1.5, still well under the budget.
3. **`docs/settings_liveness.json` was not regenerated.** The settings liveness and census tests pass
   with the three new keys (54 passed). The repo's current convention is that PRs no longer regenerate
   those files.

## Capacity simulation (`tests/test_google_trends_incremental_refresh.py::_simulate`)

109 terms, hourly wakes, 10 terms per pass. Google allows N requests a day and then blocks until
midnight. The figures are the longest gap between refreshes over days 7–42:

| Budget (requests/day) | Full only: median / worst | Incremental: median / worst |
|---|---|---|
| 216 (observed 2026-11) | 72 h / 93 h | 24 h / 24 h |
| 180 | 95 h / 95 h | 39 h / 41 h |
| 150 | 119 h / 119 h | 45 h / 46 h |

The two capacity tests pin "incremental < 48 h worst case at 216" and "full-only median > 48 h".

## Verification

- **Python.** 22 new tests in `tests/test_google_trends_incremental_refresh.py`, plus the existing
  Trends suites (store, stitcher, daemon, client, view, data API, production step): 163 passed.
  Settings census and liveness: 54 passed, 3 skipped. Help content: 43 passed.
- **Webapp.**
  - `npm run --prefix webapp typecheck` is clean.
  - `TrendsAttention.test.tsx` and `trendsMock.test.ts`: 16 passed, including 2 new screen tests and
    the new mock assertions.
  - Browser check: `npm run dev` on mock data, `/research/trends` in Chromium.
    - AAL shows `complete (1/1 windows, incremental)`, plus the notice "Updated incrementally 3 times
      since the last full download … rescaled by 0.87 … 88 shared days".
    - No false mismatch warning.
    - AM shows no notice.
    - No console errors.
- **`make local-ci`**: see the PR.

## Rollout

1. Merge. With the flag off, nothing changes.
2. Operator: `GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED=true` in `.env`, then
   `launchctl kickstart -k gui/$(id -u)/com.investyo.stack`. The live DB already has full downloads
   for most terms, so most refreshes become incremental straight away.
3. After 7 days, run the verification query, splitting by kind with `batch_id LIKE 'inc-%'`.
   Expected:
   - every term except the low-volume ones has `hours_since_ok` < 48 h;
   - each term has about one full download every 7–14 days.
4. Rollback: set the flag to false. Stored series stay valid, and each term's next refresh is full.
