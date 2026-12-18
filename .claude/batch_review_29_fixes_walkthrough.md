# Batch review 29 fixes: walkthrough (2026-12-18)

**What ran.** The review set is the 7 runtime PRs merged after review 28's set, plus review 28's own fix PR
(#1701). The Batches API job was planned under the $15 cap. The first plan was $18.79, so the per-bundle cap
went 1M -> 450k -> 350k characters and #1704 came out (its diff alone was 0.65M characters, and an archive
move is better checked with grep). That gave a worst case of $11.04. The Mac's auto-mode classifier refused
the submit, so the review ran in-session with four Sonnet reviewers. No API money was spent.

**What was found.** 7 findings, all minor. Two are fixed here:
- **br001:** a missing NYSE calendar now says so in the log.
- **br003:** a tz-aware index now drops holidays.

Two are open: br004 (operator's design choice) and br007 (speed follow-up). Three needed no change
(br002 unreachable on the live store, br005 documented at-least-once, br006 honest and logged).

**Why the tz fix returns tz-aware dates.** `_drop_non_session` drops `frame.index.normalize().isin(bad)`. If
`_non_session_dates` returned naive dates for an aware frame, nothing would match and nothing would be
dropped. The mask is computed on the wall date; the values come from the caller's own index.

**Proof.** Both new tests fail on `bed42749` and pass with the fix. The targeted bar-store and historical-store
tests and the cache-registry guard pass (591). The full `make local-ci` result is in the PR.
