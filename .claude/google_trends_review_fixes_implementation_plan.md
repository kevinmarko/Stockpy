# Google Trends review fixes — implementation plan (2026-12-14)

Source: an xhigh code review of the Google Trends refresh (daemon pass, client, store, stitcher,
viewer, dashboard ASVI step). The operator asked for every finding to be fixed by a team of five
agents and merged. Each agent verifies its findings against the code first and pushes back on any
that are wrong (say so in the report rather than "fixing" a non-bug).

Base: `main` at 13fdc7c5. Every agent works in its own git worktree, commits on a local branch
`trends-review-<letter>`, and does NOT push. The lead cherry-picks all five onto
`claude/google-trends-svi-live-drw74r`, resolves conflicts, runs the gate and opens one PR.

## Findings and owners

| # | Sev | Finding | Owner |
|---|-----|---------|-------|
| 1 | important | Splice failure waits a whole interval (168 h) for its full download; a swallowed DB read error looks like a splice failure | A |
| 2 | important | Batch row COMPLETE commits before the stitched series is saved (two transactions); a prune error records a spurious FAILED attempt | A |
| 3 | important | `stale_after_hours()` = 2 × interval with no floor: interval 0 makes every ASVI NaN, NaN/inf raises | C |
| 4 | important | `TrendReq` construction failure (network down) is recorded as an ordinary failure, not retryable, and opens no cooldown | B (client) + A (daemon record) |
| 5 | pre-existing | Full stitch silently joins unrelated scales when a seam's overlap sum is ~0 (f = 1.0 made up) | D (stitcher) + A (daemon passes the option) |
| 6 | pre-existing | Client retries a 429 twice (5 s, 10 s) and the retries skip the shared limiter | B |
| 7 | nit | New `TrendReq` per term = an unpaced cookie GET per term | B (client) + A (one client per pass) |
| 8 | nit | ASVI step and terms view read the stitched series once per symbol (≈273 / ≈400 connections) | D |
| 9 | nit | `load_batch_windows` uses `LIKE 'batch/%'`, which cannot use the index | C |
| 10 | nit | Each pass builds the whole universe before checking the hourly cap; the overrun poll repeats it every 5 s | A |
| 11 | nit | Cooldown mid-download throws away the windows already fetched; the PARTIAL branch can never run | B (client) + A (daemon uses the partial windows) |
| 12 | nit | Viewer recompute cutoff moves when incremental batches older than the newest full one are pruned | C |
| 13 | nit | Hourly-cap docs say "any rolling hour"; the 55-minute window (br15-005) allows up to 2 × cap in a real hour | E (fix the docs; keep the behaviour) |
| 14 | nit | `GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED` defaults to False, against the default-on policy | E |

## Shared contracts (code against these exactly)

### Client (B implements, A consumes) — `data/google_trends_client.py`

```python
@dataclass(frozen=True)
class TrendsFetchResult:
    windows: list[pd.Series]          # every window that came back, in order (may be partial)
    cut_short: bool                   # True when the cooldown opened before all windows were fetched
    client_error: Optional[str]       # set when no client could be built/used (network down,
                                      # pytrends import/constructor failure); None otherwise

def build_client() -> Optional[Any]:
    """One pytrends TrendReq, its constructor's cookie GET paced through
    wait_for_request_slot(); a construction failure calls note_request_failure()
    (so repeated failures open the cooldown) and returns None. Never raises."""

def fetch_windows(query_term, start_date, end_date, window_days=90, overlap_days=30,
                  *, client=None) -> TrendsFetchResult:
    """client=None builds one with build_client(). Never raises."""
```

- `fetch_overlapping_windows(...)` stays as a thin wrapper (old signature, returns
  `fetch_windows(...).windows`) for any other caller.
- 429 / TooManyRequests: no retry, `note_request_failure()` until the cooldown opens, then stop;
  timeouts and 5xx keep the backoff, and every retry goes through `wait_for_request_slot()`.
- A `client_error` must open the cooldown at once (`note_request_failure()` until it opens, or an
  explicit open helper), so the daemon stops the pass instead of burning every due term.

### Stitcher (D implements, A consumes) — `data/trends_stitcher.py`

```python
class DegenerateSeamError(ValueError): ...

GoogleTrendsStitcher.stitch_multiple_intervals(intervals, *,
        fail_on_degenerate_seam_within_days: Optional[int] = None) -> pd.Series
```

With `None` (default: the viewer's recompute) behaviour is unchanged. With N, a seam whose overlap
hits the degenerate guard (either side's overlap sum <= 1e-9) and whose last overlap date is within
N days of the final stitched date raises `DegenerateSeamError`: that seam would sit inside the
latest ASVI baseline. The dashboard step calls `ASVICalculator.compute_asvi(svi_series)` with its
default `lookback_weeks=12` (84 days), so the daemon passes N = 85 (define it once in the daemon as
`_ASVI_BASELINE_GUARD_DAYS = 12 * 7 + 1` with a comment pointing at that default) and so records
the batch FAILED "stitch failed: ...", which
is honest (CONSTRAINT #4) and leaves the stored series unchanged.

### Store (A owns the write paths; C owns reads/prune) — `data/trends_store.py`

- A: `record_batch(..., stitched_rows: Optional[list[dict]] = None, stitched_at=None)` writes the
  batch, its raw windows and (when given, status COMPLETE) the replace-stitched series in ONE
  transaction. `save_stitched_series` stays for other callers.
- A: a strict stored-series read for the splice (raise on DB error instead of returning `[]`), so
  a DB error is recorded as an error, not as `INCREMENTAL_SPLICE_FAILED`.
- C: `load_batch_windows` index-friendly; `prune_raw_batches` never prunes an incremental batch
  newer than the newest complete full batch (keeps the viewer's splice history), or fix the cutoff
  another way.

## Agent briefs (file ownership)

- **A (Opus)** `desktop/daemon_runtime.py` (Trends functions only), `data/trends_store.py`
  (`record_batch`, a strict read, `last_attempts`/reason helpers if needed). Findings 1, 2, 10,
  daemon halves of 4, 5, 7, 11. Tests: `tests/test_google_trends_review_fixes_daemon.py`.
- **B (Opus)** `data/google_trends_client.py`. Findings 4, 6, 7, 11 (client halves).
  Tests: `tests/test_google_trends_review_fixes_client.py`.
- **C (Sonnet)** `data/trends_view.py` (`stale_after_hours`, `_incremental_view`, recompute
  cutoff), `data/trends_store.py` (`load_batch_windows`, `prune_raw_batches`). Findings 3, 9, 12.
  Tests: `tests/test_google_trends_review_fixes_view_store.py`.
- **D (Sonnet)** `data/trends_stitcher.py`, `pipeline/production_steps.py` (ASVI step only),
  `data/trends_view.py` (`build_terms_view` only), plus a bulk read in `data/trends_store.py` if
  needed (a new method; don't edit C's or A's methods). Findings 5, 8.
  Tests: `tests/test_google_trends_review_fixes_stitch_bulk.py`.
- **E (Sonnet)** `settings.py` (Trends fields only), tests that pin the old default, and the
  user docs that state the default (`docs/signals/google_trends_asvi.md`, `docs/HOW_TO_GUIDE.md`).
  Findings 13, 14. Do NOT regenerate `docs/settings_field_census.*` / `docs/settings_liveness.json`
  (a nightly job does). Tests: `tests/test_google_trends_review_fixes_defaults.py`.

## Documentation step (lead, after integration)

- `docs/known_issues/google_trends_rate_limit_phase_lock_2026_11.md`: addendum "Review fixes 2026-12-14".
- `docs/signals/google_trends_asvi.md`: default on, staleness floor, degenerate-seam rule.
- `docs/architecture/testing.md`: the five new test files.
- `.claude/google_trends_review_fixes_task.md` and `..._walkthrough.md`.

## Gate

Targeted Trends tests + `make local-ci ARGS="--profile quick"` (runtime code). Defaults changed:
`GOOGLE_TRENDS_INCREMENTAL_REFRESH_ENABLED` False → True.
