# Paper heat "account equity unknown": implementation plan (backlog A1)

Approved by the operator as the wave brief (coordinating session, 2026-11-25); no separate plan-mode
review.

## Goal
Find out why `_paper_account_equity()` is reported as returning None on every cycle (827 "Portfolio
heat unmeasured (NaN; account equity unknown)" lines over 2026-11-21..25). Fix the read so a real
ledger produces its real equity, and keep a truly unknown equity as None (CONSTRAINT #4).

## Steps
1. Reproduce with an isolated paper store shaped like a daemon's book: cash, main_pipeline plus
   sleeve positions, a short, and positions marked at cost.
2. Rule each None branch in or out: non-finite mark, unreadable ledger, non-positive total, filter,
   called before the store is populated.
3. Find every emitter of the counted log line (`EvaluationEngine._heat_limit_breached`).
4. Fix the confirmed cause at the smallest scope, and make the silent None branch log its value.
5. Grep the real-money consumers (AgenticQueueStep, execution/queue_builder.py, engine/advisory.py)
   for the heat-halted Action Signal.
6. Docs: a known_issues write-up and README row, plus the architecture note in
   `docs/architecture/simulation-eval-reporting.md`. CLAUDE.md is unchanged (no rule changed).
7. Verify: the targeted tests, then `scripts/local_ci.py --profile quick`.
