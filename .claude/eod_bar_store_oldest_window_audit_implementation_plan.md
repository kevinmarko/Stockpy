# Bar store: the weekly audit also checks the oldest window (option C)

## Context

**The problem.** About 1,160 dividend-adjusted series in the bar store (`data/eod_bar_store.py`, `fmp_eod_bars.db`) still hold FMP's 2026-11-27 history, seeded from the pickle. FMP revises dividend-adjusted history non-uniformly (T, TPL, ELPC…), as `docs/known_issues/eod_bar_store_pickle_seed_vs_fmp_history_2026_12.md` found. The operator chose **option C**: widen the old-history audit, as a cheaper and gradual alternative to a full re-verify.

**What the live store shows (read-only, 2026-12-09):**
- The weekly audit already reaches **every** series. Last night's pass audited all 2,493 seeded series (1,162 dividend-adjusted, 1,331 non-split), one random 20-bar window each.
- Only 5 windows mismatched, and each was fully refetched.
- So "more symbols per job" adds nothing. The gap is **where in each history** the audit looks.

**The key fact: revisions reach back to the first bar.**
- A revision at date E (a changed dividend, a spin-off, a special dividend) re-scales every bar *before* E.
- So the oldest bars are touched by every such revision.
- A random 20-bar window in a 22-year series catches a 2010-dated revision only about 25% of the time. The oldest window always catches it.
- FMP's old bars are otherwise stable: 2,488 of last night's 2,493 random windows matched exactly. Checking the oldest window weekly should therefore not cause repeat refetches.

**Intended outcome:**
- Stale seeded series are found and refetched within about one weekly audit cycle (~12-16), at most 300 MB per job.
- Afterwards, every series is checked weekly against the revision type FMP actually makes.

## Design

### `data/eod_bar_store.py`

1. **`_audit` compares two windows instead of one.**
   - **First, the oldest `AUDIT_WINDOW_BARS` stored bars** (`dates[0:20]`), logged as step `audit_oldest`.
   - **Then the existing seeded random window** (step `audit`), drawn only from `dates[20:]` so it never overlaps the first.
   - With fewer than 40 eligible bars, only the oldest window runs. With fewer than 20, neither runs; `last_audit_utc` is still set, as today.
   - **A mismatch in either window** → `_full_refetch(..., "audit")`, then return. The random window is skipped once the oldest has already triggered a refetch.
   - **Unchanged:**
     - the cutoff that excludes the top-up overlap;
     - an empty FMP answer is not a mismatch;
     - the `last_audit_utc` write;
     - the 300 MB refetch allowance. Past it, a series goes `rescale_pending` and is first in the next job (`estimate` already orders pending first).
2. **`_bytes_needed`:** an audit due adds `2 * AUDIT_WINDOW_BARS * ROW_BYTES_ESTIMATE` (about 5.6 KB) instead of one window, so admission stays an upper bound.
3. **Constants:**
   - add `AUDIT_WINDOWS = 2`;
   - update the comments on `AUDIT_WINDOW_BARS` and `AUDIT_INTERVAL`;
   - update the `_audit` docstring to say why the oldest window is used (prefix revisions).
4. **No schema change, no new setting** (store method, not a tunable), no change to the CLI. `python -m data.eod_bar_store audit` gets the new behavior automatically.

### FMP bandwidth (operator-approved under option C; stated for the record)

- **Audit fetches:** about 2,700 series × 40 bars × 140 B ≈ **15 MB a week**, up from about 7.6 MB.
- **First-pass refetches:** only for series whose oldest bars FMP has since revised. That is the stale set option B would have refetched, minus the clean ones.
  - **Worst case:** all ~2,500 seeded series × ~0.77 MB ≈ **1.9 GB**.
  - **Bound:** at most 300 MB per job, so it is spread over several nightly jobs, in bulk hours.
- **Headroom today (`python -m data.fmp_usage`):**
  - 21.7 GB of 40 GB used in the 30-day window;
  - 12.3 GB job headroom;
  - bulk budget 1.5 GB a day and 4 GB a week (132 MB used).
- **The mismatch-rate alert** (>20% of compares in one job) may fire during the first pass. That is honest: FMP did revise those series. The known-issues doc will say to expect it in the week of 12-16.
- **Timing:** no extra job is started. The pass happens at each series' next weekly audit (~12-16), inside the jobs that already run. The operator may run `audit` sooner; that is their call.

### Tests (`tests/test_eod_bar_store.py`, extend)

- **Oldest-window catch:** a revision confined to bars before an early date (e.g. only the first 30 bars change).
  - The oldest window detects it and a full refetch follows.
  - The store then equals FMP's new answer.
  - The mismatch log has step `audit_oldest`.
- **The random window still catches** a mid-history revision when the oldest window is clean (bars 200–260 revised; date seed fixed so the window hits). Steps logged: `audit_oldest` ok, then `audit` mismatch.
- **No overlap:** the random window's `from_date` is after the oldest window's last date. With fewer than 40 eligible bars, there is one audit fetch only.
- **Clean series:** two audit fetches, no refetch, `last_audit_utc` set; the next run inside 7 days makes zero audit fetches.
- **`estimate`:** an audit-due symbol's bytes include `2 * AUDIT_WINDOW_BARS * ROW_BYTES_ESTIMATE`.
- **Allowance:** with `refetch_allowance_bytes` too small, an oldest-window mismatch leaves the series `rescale_pending` with nothing appended.
- **Existing tests:**
  - re-run `test_weekly_audit_runs_once_a_week_and_refetches_on_mismatch`. Its all-history revision is caught by the oldest window, and the call count stays at 3. Update the comment.
  - re-run `test_eod_bar_store_import.py`'s seeded top-up test and any other test that counts vendor calls. Adjust counts only where the extra window legitimately adds a call.

### Docs

- `docs/known_issues/eod_bar_store_pickle_seed_vs_fmp_history_2026_12.md`:
  - status line → "Option C chosen 2026-12-09";
  - a dated section with the oldest-window rationale, last night's 5/2,493 result, the bandwidth bound and what to expect the week of 12-16 (refetch counts, a possible rate alert);
  - how to check progress read-only: `eod_mismatch_log` rows with step `audit_oldest`, and the count of `source LIKE 'pickle:%'`.
- `docs/FMP_INTEGRATION.md` §"The weekly audit" (~line 807): two windows, why, cost (~5.6 KB per symbol-variant).
- `docs/architecture/testing.md`: the `test_eod_bar_store.py` row adds "the oldest-window audit".
- `docs/known_issues/README.md` row: update its status.
- `.claude/eod_bar_store_oldest_window_audit_{implementation_plan,task,walkthrough}.md`.

## PR

- **Branch:** `eod-bar-store-oldest-window-audit`. Template headings: Summary, Domain touched, Test plan.
- **Defaults changed:** the bar store's weekly audit fetches one extra 20-bar window per series. It refetches a series when its oldest bars changed. There is no setting, and nothing touches real money, Robinhood or the queue.
- **When it takes effect:** bar-store jobs run as scripts (lab scheduler, refresh_validations, train jobs), so it applies from the next job after merge. The daemon only reads the store; a deploy restart is not needed for it, but deploy per the usual flow if other runtime code moved.
- **Lab interaction:**
  - Refetched series change the bars tonight's lab pass reads; that is the intended correction.
  - Frozen reads are untouched (write-once).
  - Merge it after tonight's 02:30 ET pass or before 20:00 ET. Either is fine; it is not a method change for any group.

## Verification

- `pytest tests/test_eod_bar_store*.py -n 6`: zero failures.
- `make local-ci ARGS="--profile quick"`: green; paste the table into the PR.
- After merge, read-only on the Mac the morning after the first jobs:
  - `eod_mismatch_log` grouped by step and action (expect `audit_oldest` rows);
  - `eod_coverage` count of `source LIKE 'pickle:%'` falling;
  - `rescale_pending` count;
  - `python -m data.fmp_usage` bulk-use line within budget.
