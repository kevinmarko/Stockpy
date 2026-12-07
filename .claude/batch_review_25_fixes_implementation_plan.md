# Batch review 25 fixes: implementation plan

Scope: verify and fix the three findings of batch review 25 (API batch
`msgbatch_017T3Vb7CCrsedPujRCbfD3p`, PRs #1669-#1674, $3.45).

1. Verify each finding on main d58b267 with a test that fails there.
   - br001: a `_HeldScope` left open, `close_cycle` (no timeout announcement),
     then a new scope opens and closes: assert `_CYCLE_OWNER is None`.
   - br002: memo quote 3600 s old, cold ratios cache, `get_fundamentals`:
     assert the stamp is a fresh quote's price and time.
   - br003: mutation test (revert each review 24 fix in a scratch worktree).
2. Fix.
   - br001: `close_cycle` calls `_release_sizing_cache_scopes()` (fail closed:
     a dropped scope only makes the cache read the store).
   - br002: `_fetch_ratios` stamps with a quote no older than
     `MARKET_DATA_QUOTE_TTL_SECONDS`; else one fresh `/quote`; on failure
     unstamped (not cached).
   - br003: a `get_fundamentals` test that pins the stamp's arrival time.
3. Documentation: `docs/known_issues/batch_review_25_fixes_2026_12.md` (review 13/24
   format, footer), a row in `docs/known_issues/README.md`, comments in
   `pipeline/cycle_abandon.py` and `sizing/kelly.py`. CLAUDE.md unchanged (no rule
   or command changed).
4. Gate: targeted tests + `scripts/local_ci.py --profile quick`; merge; deploy.
