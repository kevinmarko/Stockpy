# Plan — last two open items from #1185 (2026-11-18)

Two agents, one worktree each. Each first confirms the suspected bug with a failing reproduction test
against the real code, and fixes it only if confirmed (otherwise commits at most a test pinning the
correct behavior).

1. **`latest_bar_date` lookup error read as a cold start** (Opus, `data/historical_store.py`). Distinguish
   "no rows" from "lookup failed"; on a failure write nothing and reuse `get_bars`' existing DB-error
   fallback; never record the PR #1187 scale check. New tests in
   `tests/test_bar_store_latest_bar_date_lookup_error.py`.
2. **`execution/macro_snapshot.py`'s cached SAHMREALTIME read** (Sonnet). Trace the cache's writers and
   the consumer chain; if always empty, fetch SAHMREALTIME through the existing bounded FRED writer and
   keep the empty/stale case honest.

Docs: the two known-issue files, `docs/known_issues/README.md`, `docs/architecture/data-layer.md`.
Verification: targeted suites, mutation checks, then `python scripts/local_ci.py --profile pr`; merge
when green (operator: "fix everything and merge when ready").
