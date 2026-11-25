# Symbol rating: unknown holding never recorded as "not held" (B5): walkthrough (2026-11-25)

Plan: `.claude/symbol_rating_is_held_unknown_implementation_plan.md`. Write-up:
`docs/known_issues/symbol_rating_unknown_holding_recorded_not_held_2026_11.md`.

## The bug
NaN `Robinhood Shares` means the Robinhood account snapshot was unknown (a measured "not held" is 0.0).
`_record_symbol_ratings` computed `float(NaN or 0.0) > 0`, which is False, and stored `is_held=False`. Auto-drop
(on by default) reads the newest row's `is_held`, so a possibly-held symbol on a BAD streak became drop-eligible.
It was actually dropped only if the live held set was also unknown, which takes two failures.

## Design (operator's choice)
`is_held` is NOT NULL, and SQLite can't drop that constraint without a table rebuild. Three options went to the
operator. They picked an **additive `held_known` column**, which follows the repo's only existing migration pattern.

## Commits
1. `c1ae7b7`, B5:
   - store: column (deferred), idempotent never-raising migration, writer, fail-open auto-drop, `get_recent`;
   - pipeline: the writer and the diagnostic column;
   - tests and docs.
2. `9d853db`, an unrelated webapp test race found by the first quick-gate run. Two S3 re-base tests in
   `RuleTests.test.tsx` asserted detail-derived text right after `findBy`, while the banner first renders from the
   list's fallback (`loading…`). Delaying the detail mock 400 ms reproduces both failures deterministically. The
   test-only fix is `waitFor`.
3. `a4a46f3`, the state-snapshot follow-up the operator asked for mid-session. `_rating_is_excluded(is_held=None)`
   now returns False, and the writer passes None for NaN shares.

## Evidence (before = origin/main or HEAD~ source files swapped back, tests unchanged)
| test | before | after |
|---|---|---|
| NaN shares recorded | `assert False is None` | unknown (None) |
| auto-drop, unknown newest row | `'AAA' not in {'AAA','BBB'}` fails | AAA kept, BBB (measured) dropped |
| old-schema migration | no `held_known` column | added, idempotent, legacy rows read as measured |
| diagnostic column, NaN shares | `['Yes'] == ['No']` fails | "No" |
| state snapshot `symbol_rating_excluded`, NaN shares | `assert True is False` | false (measured control still true) |
| BAD streak counts the outage cycle; read-only store on un-migrated table | pass (guard) | pass |
| RuleTests S3 re-base, detail delayed 400 ms | both fail (`Received: loading…`) | both pass |

Sweeps: 930 passed (rating, production_steps, portfolio_sync, state_snapshot, sleeves, advisory_inputs, data_api);
269 passed (main_orchestrator, state_snapshot, symbol_rating, archive smoke).
RuleTests.test.tsx full file: 3/3 green after the fix, and 3/3 again after the rebase (50 tests, main added 4). After the rebase: 739 passed, including main's new `tests/test_claude_artifact_naming.py`.

Quick gate, final run after rebasing onto origin/main (9 new commits, no conflicts; clean worktree, HEAD 9a92379). The pre-rebase 2nd run (a4a46f3) gave the same result:

| step | result | time |
|---|---|---|
| lint | PASS | 0.1s |
| webapp-typecheck | PASS | 21.4s |
| webapp-test | PASS | 145.0s |
| webapp-build | PASS | 23.8s |
| bandit | PASS | 17.2s |
| ml-audit | SKIPPED (no watched path changed) | 0.0s |
| ml-lookahead | SKIPPED (no watched path changed) | 0.0s |

The 1st run was red only on `webapp-test`, `RuleTests.test.tsx` "says the excluded count is unavailable…". See
commit 2.

## Defaults / real-money effect
No setting or default changed. A **schema change** lands on the operator's live DB: one nullable column added on
the first write-mode open. It is additive, needs no data rewrite, and existing rows are untouched. Auto-drop
behaviour changes only for a symbol whose newest rating row came from an unknown-snapshot cycle: it is now kept
(fail open). No order path touched.
