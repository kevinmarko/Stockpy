# FMP analyst refresh spread: walkthrough

- Before: a row fetched at 16:00 UTC was "stale" at 00:00 UTC (hours since midnight of its `as_of` date), so all rows aged out together and ~30 names refreshed per cycle in alphabetical order.
- After: `_apply_fmp_analyst` reads `analyst_latest_status` once, treats a row as fresh while `now - fetched_at < FMP_ANALYST_REFRESH_HOURS`, sorts the due symbols stalest-first, fetches until the analyst share's deadline, and serves everything else from the archive (NaN only without a row). A symbol with a real row whose fetch came back empty waits `hours/4` before the next try; no sentinel is written.
- Archive: still one row per (symbol, as_of); nothing is written for a symbol that was not fetched.
- Verification: see the PR description (targeted tests and the quick local-ci table).
