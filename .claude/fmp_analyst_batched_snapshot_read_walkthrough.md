# Walkthrough: FMP analyst batched snapshot read (batch review 22 br006)

## What was wrong
`pipeline/production_steps.py::_apply_fmp_analyst` ended with a loop calling
`store.get_analyst_snapshot(sym)` for every symbol: ~260 locked SQLite queries every cycle, even when
no symbol was fetched. PR #1655 had already batched the freshness check (`analyst_latest_status`).

## What changed
- `data/historical_store.py`: `HistoricalStore.analyst_latest_snapshots(symbols)`, next to
  `analyst_latest_status`. One locked read (chunked at 500) returning each symbol's newest row in
  `get_analyst_snapshot`'s exact nine-key shape. `PRIMARY KEY (symbol, as_of)` makes the `MAX(as_of)` join
  return the same row as `ORDER BY as_of DESC LIMIT 1`. `{}` on any failure, partial chunks discarded.
- `pipeline/production_steps.py`: `_read_final_analyst_snapshots(store, symbols)`, and the final loop
  reads it once, AFTER the cycle's upserts, so it serves this cycle's fetches (no per-symbol re-read
  needed). It falls back to the per-symbol read for every symbol when the store has no batch method or
  the batch raises, returns `{}`, or returns a non-dict (CONSTRAINT #6: a bad batch costs queries, never
  a dropped or invented consensus). The in-loop `prev` read on an empty fetch is per-fetch work and stays.
- Known, accepted edge: an archive with no row for any symbol also returns `{}` and takes the old
  per-symbol path, at today's cost (rare: uncovered symbols get a `fmp-no-data` sentinel).
- Output is unchanged: `Analyst_Target_Consensus`, `Analyst_Target_Upside`, `Analyst_Grade_Score` and
  the archive. **Defaults changed: none** (no setting added or changed).

## Evidence (run this session)
- New `tests/test_fmp_analyst_batched_snapshot_read_2026_12.py`: 17 passed. Store parity across 1,203
  symbols and the 500-symbol chunk boundary; bit-identical dashboard frame with and without the batch on
  a fake and a real store; three fallback shapes; four query-count tests (260 steady-state symbols:
  1 batch read, 0 per-symbol reads, was 260). Mutation check: with the batch disabled, 10 of the 17 fail
  (all four count tests, the fallback tests and the real-store parity test), and the 7 that still pass
  are the store tests and the fake-store parity test, which is right because output does not change.
- Neighbours: `test_fmp_analyst_refresh_spread_2026_12`, `test_production_steps_analyst_failure_sentinel`,
  `test_fmp_analyst_future_fetched_at_br22`, `test_fmp_pr6_analyst_grade_counts`, `test_fmp_feeds_company`,
  `test_process_global_cache_isolation`: 165 passed together with the new file; `test_historical_store.py
  -k analyst`: 7 passed; `test_claude_artifact_naming` + `test_pilots_testing_health`: 37 passed.
- `scripts/local_ci.py --profile quick`: lint PASS, bandit PASS, webapp-typecheck PASS, webapp-test PASS,
  webapp-build PASS, ml-audit and ml-lookahead SKIPPED (no watched path changed). The webapp steps first
  errored with `webapp/node_modules is missing`; after `npm ci --prefix webapp` they were re-run alone
  (`--only webapp-typecheck,webapp-test,webapp-build`) and passed.
- `/verify`: `ruff check . --select=F821,F822,F823,E9` -> `All checks passed!`;
  `make ci` -> `26399 passed, 32 skipped, 405 warnings in 474.41s (0:07:54)`, exit 0.

## The red first `make ci` run (reported, not hidden)
The first run was red: `1440 failed, 24959 passed, 32 skipped`. 1409 of the failures were
`TypeError: get_logger() takes 1 positional argument but 3 positional arguments (and 1 keyword-only
argument) were given`, in the API test files. A sample (`test_state_api`, `test_ws_api`,
`test_ws_api_live_chat_reject_visible`) failed identically (32 of 46) on a clean `origin/main` worktree,
so it is not from this change. Cause: this container's venv resolved `opentelemetry-api 1.46.0`, which
made `opentelemetry._logs.get_logger` keyword-only after `name`, while `fastapi 0.165.1` still calls it
positionally. FastAPI requires `opentelemetry-api>=1.44.0`, so `1.45.3` works. Fixed in this container's
venv only (`pip install opentelemetry-api==1.45.3`; sample 46 passed, `pip check` clean), then
`make ci` was re-run from step 1 and was green.
**Not changed in the repo:** `requirements.txt` pins neither OpenTelemetry nor an upper bound on
`fastapi`, so any fresh venv or cloud session can resolve the same broken pair. A pin is a dependency
change (full `local-ci` tier) and is the operator's call; flagged in the PR.

## Merge
- The PR was opened as a draft by this session's rules and merged only on the operator's explicit ask
  ("merge it") after they marked it ready. Main moved twice while it waited: the first rebase was
  clean; the second (#1669, which fixed br007 and br008) conflicted in
  `docs/known_issues/batch_review_22_fixes_2026_12.md`. Resolution: this PR's fixed br006 row plus
  #1669's fixed br007/br008 rows, the intro line corrected (it had said two follow-ups were open),
  one combined follow-up paragraph, footer `raised=14 fixed=10 open=0` (7 fixed in the review PR,
  br006/br007/br008 in follow-ups, 4 closed with no change).
- The operator's nightly local-ci status was not checked: it is a file on the Mac and no machine
  could be attached to this session. Unknown, not green.

## Not done
- `data/analyst_revisions.py:370` also reads `get_analyst_snapshot` per symbol (a different on-demand
  path); it could use the new method later. Out of scope for br006.
