# Google Trends rate-limit phase lock — walkthrough

Plan: `.claude/google_trends_rate_limit_phase_lock_implementation_plan.md`. Write-up:
`docs/known_issues/google_trends_rate_limit_phase_lock_2026_11.md`.

## How it was found

The operator asked "what's next on fixing this?" a month after the 2026-10 Trends rework went live. Read-only
MCP queries against the live DB showed 264 of 278 failed batches were rate-limited. Grouping by term showed
the *same* terms failing 7 days out of 7. One morning's timeline (2026-11-19) made the mechanism visible:
each hourly wake completed about 6 terms, the 7th hit Google's block, and the next one or two wakes failed on
their first request. ARR's attempts were at 03:19, 03:35, 03:41 and 04:25 on four consecutive days, each one
failing.

## The idea worth keeping: a phase lock

A scheduler that says "next try = last try + interval" keeps whatever order the terms are in today.
Disturbances like a rate limit hit the same position in that order every day, so they hit the same terms.
The 2026-10 rule ("any attempt counts, so dead terms don't crowd others") was right for terms Google has no
data for, but wrong for rate-limit failures, which aren't about the term. Treating the two differently
breaks the lock: a blocked term is retried first on the next wake.

The regression test simulates 3 days of hourly wakes against a fake Google that blocks after 3 terms. Run
against the *old* function (scratch script, not committed), 4 of 12 terms starved on every day, which
reproduces the live pattern. Under the new rule none starve. A test that can't fail under the bug proves
nothing, so this check matters.

## Dashboard ASVI age

The same diagnosis showed ARR's dashboard ASVI built from 13-day-old data with nothing marking it. The
dashboard now uses the Search Attention screen's staleness rule (`data/trends_view.stale_after_hours()`,
made public for this) and shows NaN past it, or when the age is unknown. The column is display-only; no
signal or size reads it.

## Verification (this session)

`make local-ci` (PR profile):

| step | result |
|---|---|
| lint | PASS |
| offline | 15318 passed, 2 failed (see below) |
| coverage | skipped (needs offline green) |
| slow | PASS (53) |
| webapp-typecheck / test / build | PASS (2208 tests) |
| bandit | PASS |
| pip-audit | PASS (no known vulnerabilities) |
| ml-audit / ml-lookahead | skipped (no watched path changed) |

The 2 offline failures:

- `test_settings_liveness.py::TestCommittedArtifactIsFresh`: `docs/settings_liveness.json` was stale.
  It had shifted line numbers in `data/trends_store.py`, from this change, and in
  `investyo_mcp_server.py`, already stale on `main`. Regenerated with
  `scripts/settings_liveness.py --write`; the test and the settings census then passed (57 passed).
- `test_daemon_advisory_shadow_equivalence.py::test_shadow_queue_and_recommendations_match_golden`
  (JNJ Kelly fields): **also fails on a clean `origin/main` worktree** in this container, twice in a
  row. It is not caused by this change, which touches no sizing code. It is most likely
  environment-dependent GARCH numerics in a fresh venv. Not fixed here.

Targeted Trends suites: 164 passed (store, daemon, production step, viewer, data API, snapshot parity).

## Not verified here

The live daemon. After a restart, the first wakes should retry ARR, CGBD, NTDOY and GS first. Run the
verification query in the write-up about a week later.
