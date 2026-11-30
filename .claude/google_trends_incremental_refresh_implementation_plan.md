# Google Trends incremental refresh: implementation plan

**Status:** Approved by the operator (2026-11-30), with the recommended answers below. Built 2026-11-30; three
deliberate changes from this plan are listed in the walkthrough
(`.claude/google_trends_incremental_refresh_walkthrough.md`, "Changes from the plan").
**Branch:** `claude/google-trends-svi-live-drw74r`.
**Tier:** Data layer and daemon runtime. Display-only: nothing that scores, sizes or places trades
reads Google Trends. Under the freeze it counts as an enhancement to an existing feature (operator
rule, 2026-11-20).
**Why:** [`docs/known_issues/google_trends_rate_limit_phase_lock_2026_11.md`](../docs/known_issues/google_trends_rate_limit_phase_lock_2026_11.md),
section "Capacity limit found during verification".

## Problem in one paragraph

Every refresh downloads a whole year for a term: six overlapping 90-day windows, so 6 requests.
Google lets the daemon complete about 36 terms a day (about 216 requests). The tracked universe is now
about 109 terms, so each term is refreshed about every 3 days. That is longer than the 48 h staleness
limit, so a typical term's dashboard ASVI is NaN for part of every cycle.

## Idea

On a routine refresh, download only the **newest** 90-day window (1 request). Rescale it onto the
stored series using the days the two share, and replace the stored days from the window's start
onward. Re-download the full year on a slower schedule to keep the long history anchored.

Cost per term over 14 days: 1 full download (6) + 13 incremental (13) = 19 requests, against 84 today
(4.4× fewer). For 109 terms that is about 148 requests a day, against roughly 216 that Google allows,
so every term can refresh daily with room to spare.

### Why the current ASVI does not depend on the splice

`ASVI_t = ln(SVI_t) − ln(median(SVI_{t−84 … t−1}))`, with a 12-week lookback by default
(`ASVICalculator.compute_asvi`). The newest window covers 90 days, so the latest ASVI and its whole
84-day baseline come from that **one** Google request, all on one scale. Multiplying a series by a
constant factor `f` cancels out:
`ln(f·x) − ln(median(f·y)) = ln(x) − ln(median(y))`.

So the latest dashboard ASVI after an incremental refresh equals the ASVI of the raw new window
alone. The only exceptions are days at the 0.1 floor (`epsilon`), which a factor can move across. An
error in `f` only shifts how the **older** history lines up on the Search Attention chart. The periodic
full download corrects that. One test pins this property (see Tests).

## Design

### 1. Settings (`settings.py`, section 26)

| Setting | Default | Meaning |
|---|---|---|
| `GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED` | `False` | Master switch. Off means today's behaviour exactly. |
| `GOOGLE_TRENDS_FULL_REFRESH_DAYS` | `14` (`ge=1`) | A term gets a full 6-window download when its newest complete **full** batch is at least this old, or when it has none. |
| `GOOGLE_TRENDS_INCREMENTAL_MIN_OVERLAP_DAYS` | `30` (`ge=7`) | Fewest shared, non-zero-sum days needed to rescale a new window onto the stored series. Below this the incremental batch fails and the term is marked for a full download. |

**Default off**, following the default-value policy: the operator turns it on, restarts, and checks
the 7-day query. Open question 1 asks whether to ship it on instead.

### 2. Batch kind (`data/trends_store.py`)

- Add a nullable `kind` column (`String(16)`) to `trends_download_batches`. Values are `"full"` and
  `"incremental"`; `NULL` means `"full"` (every existing row).
- Migrate in `TrendsStore.__init__` with an idempotent `ALTER TABLE trends_download_batches ADD COLUMN
  kind VARCHAR(16)`, only when the column is missing. Use `inspect()`, the pattern from
  `data/paper_account_store.py::_ensure_account_exists`. A failed migration is logged; the store then
  treats every batch as full, and the daemon falls back to full downloads.
- `record_batch(..., kind="full")` gains the keyword argument. `_batch_to_dict` reports
  `kind` (`"full"` for NULL).
- New `last_full_complete(term) -> Optional[datetime]` and a bulk `last_full_completes() -> dict`
  (one query, like `last_attempts`), used by the scheduler.
- `prune_raw_batches` **must change**. Today it keeps the newest `keep` complete batches, so 14 daily
  incremental batches would prune away the only full batch. That full batch is what the Search
  Attention screen draws its windows and seams from. New rule: keep the newest `keep` complete
  batches **of each kind**, and never delete the newest complete full batch. Partial and failed
  handling is unchanged.

### 3. Splice (`data/trends_stitcher.py`)

New `GoogleTrendsStitcher.splice_newest_window(stored: pd.Series, window: pd.Series, *, min_overlap_days: int) -> tuple[pd.Series, dict]`:

1. `overlap = stored.index ∩ window.index`. Fewer than `min_overlap_days` raises `ValueError`.
2. `f` comes from the existing `get_scaling_metadata` (the single source of truth for `f` and the
   overlap). If either overlap sum is ≤ 1e-9, raise `ValueError` rather than use the `f = 1.0`
   pass-through. A full stitch can tolerate that pass-through; a splice can't, because it would
   silently join two scales.
3. Result: `stored` for dates **before** `window.index[0]`, plus `window * f` for every window date,
   sorted.
4. Returns `(series, {"f": f, "overlap_days": n, "window_start", "window_end", "sum_stored",
   "sum_window"})` for the batch reason and the view.

**No averaging over the overlap.** The full stitch averages each seam once. Doing that on every daily
splice would rewrite the last 89 days again each day, blending older samples into newer ones. The new
window is Google's most recent sample of those days, so it replaces them.

### 4. Daemon (`desktop/daemon_runtime.py::maybe_refresh_google_trends`)

Due-term selection (`_google_trends_due_terms`) is **unchanged**: rate-limited first, then
never-attempted, then oldest attempt. For each due term, the kind is chosen at fetch time:

```
incremental if  flag on
            and term has a complete full batch younger than GOOGLE_TRENDS_FULL_REFRESH_DAYS
            and the stored series exists and its last date >= today − (window_days − min_overlap)
            and the term is not marked "needs full" (latest batch reason starts "incremental:")
otherwise full (today's code path, untouched)
```

Incremental path:

- `fetch_overlapping_windows(sym, today − window_days, today, window_days, overlap_days)` returns
  exactly one window (`plan_windows` gives one pair when the range ≤ `window_days`), so it shares
  the client's rate limiter, cooldown and partial-day handling.
- `windows_expected = 1`, `kind = "incremental"`.
- The window came back and the splice succeeded: `status = complete`, then
  `save_stitched_series(sym, rows, finished_at, replace=True)`, as today.
- The splice raised: `status = failed`, `reason = "incremental: <why>; full download next"`. The
  next attempt for this term is full (rule above). The stored series is left unchanged.
- No window, or the cooldown opened: the same statuses and `RATE_LIMIT_REASON` reasons as today,
  so the phase-lock fix applies unchanged.

The per-symbol `try/except` (CONSTRAINT #6) and the cooldown break are kept as they are.

### 5. Search Attention view (`data/trends_view.py`, `api/data_api.py`, webapp)

- `build_svi_view` keeps drawing raw windows and seams from the newest complete **full** batch
  (`latest_batch(..., complete_only=True, kind="full")`).
- New `out["incremental"]`: `null`, or `{"splices_since_full": n, "last_at", "factor", "overlap_days",
  "window_start", "window_end"}` from the latest complete incremental batch's reason metadata. Store it
  as JSON in `reason`, so the schema needs no extra column.
- `recompute_check` compares a fresh stitch of the full batch with the stored series. After a splice
  they differ by design. When an incremental batch is newer than the full batch, the check covers
  only dates **before** the newest splice window's start, and the response reports
  `"scope": "before_last_splice"`. Without that, the screen would show a mismatch that isn't a bug.
- Webapp (`webapp/src/screens/…SearchAttention…`, `api/types.ts`, `client.ts`, `mock.ts`): one
  small line under the batch card, "Updated incrementally N times since the last full download
  (factor f, overlap d days)", plus a mock fixture with and without `incremental`. This is the only
  UI change. It needs typecheck plus the `npm run dev` browser check, per CLAUDE.md.

### 6. What does not change

- `_google_trends_due_terms`, `last_attempts`, `RATE_LIMIT_REASON`, and the cooldown logic.
- The dashboard `Google_Trends_ASVI` staleness rule (`stale_after_hours()`). An incremental save
  updates `stitched_at`, so freshness works without changes.
- `ASVICalculator`, and the full stitch (`stitch_multiple_intervals`).
- With the flag off, every code path is today's. A test pins that.

## Tests

| File | New / changed tests |
|---|---|
| `tests/test_trends_stitcher.py` | splice keeps pre-window history bit-identical; window dates equal `window·f`; `f` matches `get_scaling_metadata`; too little overlap raises; zero-sum overlap raises (no 1.0 pass-through); **latest ASVI after a splice equals the ASVI of the raw window alone** (scale cancels) |
| `tests/test_trends_store.py` | `kind` migration on a DB created with the old schema (column added, old rows read as full, idempotent on a second init); `record_batch(kind=…)`; `last_full_completes`; prune keeps the newest full batch when 20 incremental batches follow it |
| `tests/test_google_trends_daemon.py` | flag off → 6 windows requested, identical to today; flag on with a recent full batch → 1 request, `kind=incremental`, series spliced; full batch older than `FULL_REFRESH_DAYS` → full; failed splice → next attempt full; rate-limited incremental still retried first; **capacity simulation**: 109 terms, fake Google allowing ~216 requests a day, 14 days. With the flag on, every term's `hours_since_ok` stays < 48 h after warm-up; with it off, gaps are ~60 h (today's live result) |
| `tests/test_trends_view.py`, `tests/test_data_api_trends_svi.py` | `incremental` block present / null; recompute check scope after a splice |
| webapp | mock parity; screen test for the incremental line |

No-lookahead: a splice only uses data Google returned up to `today` and never reaches into later dates.
`ASVICalculator`'s own perturbation tests are unchanged and still cover the ASVI.

Verification: the targeted files above, `npm run --prefix webapp typecheck` plus a browser check, then
`make local-ci` with its table in the PR.

## Documentation (part of the deliverable)

- `docs/signals/google_trends_asvi.md`: the refresh schedule (full vs incremental), the scale
  cancellation argument, and the three settings.
- `docs/architecture/data-layer.md`: the entries for `trends_store.py` (kind column, prune rule),
  `trends_stitcher.py` (splice), `google_trends_client.py` (unchanged; one window per incremental call).
- `docs/known_issues/google_trends_rate_limit_phase_lock_2026_11.md`: capacity section, filled in with
  the PR and later the post-rollout check.
- `docs/settings_liveness.json`: regenerate (`scripts/settings_liveness.py --write`).
- `.claude/google_trends_incremental_refresh_{task,walkthrough}.md`.
- `CLAUDE.md`: no change (no rule or top-level fact changes).

## Rollout and check

1. Merge with the flag off. Nothing changes.
2. Operator: `GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED=true` in `.env`, then
   `launchctl kickstart -k gui/$(id -u)/com.investyo.stack`.
3. After 7 days, run the verification query with `kind` added. Expected: every term except the
   low-volume ones has `hours_since_ok` < 48 h, and each term has about 1 full batch for every
   13 incremental ones.
4. Rollback: set the flag to false. Stored series stay valid, and the next refresh of each term is
   a full download.

## Decisions (operator, 2026-11-30: all three recommendations accepted)

1. **Default on or off?** Recommendation: off, then turn it on after merging. It is display-only, so
   shipping it on is defensible, but off keeps `git pull` from changing behaviour.
2. **Full re-download every 14 days?** 7 days costs about 1.71 requests per term per day (6 + 6
   over 7 days; about 187 a day for 109 terms, still under the limit). 14 days costs about 1.36 and leaves more
   margin. Recommendation: 14.
3. **Low-volume terms** (AGLT, MSGK, VABK, VSXY, CGBD, UPBD) keep failing either way. Leave them out
   of scope here, or also add a back-off after N partial batches? Recommendation: separate,
   later change.

## Out of scope

- Trimming the Trends universe (option C in the known-issue doc).
- Any use of Google Trends in signals, sizing or the queue.
- Replacing pytrends.
