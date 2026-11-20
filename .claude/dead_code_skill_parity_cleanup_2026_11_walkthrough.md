# Walkthrough: Track 2c cleanup (2026-11-20)

## What changed
- **Skill parity.** The Antigravity copy of `agentic-discovery` was missing the rule that the skill never runs inside the
  unattended agentic cycle. Parity was only tested for a hand-picked few skills, so the drift went unnoticed; the test now
  walks every skill present in both `.claude/skills` and `.agents/skills`.
- **`RunContext.build_universe_fn`.** A required constructor argument nothing ever called. Every caller had to pass a dummy
  lambda, which made it look as though the runner built its own universe. It doesn't: `build_universe_detailed()` is the
  one builder (CLAUDE.md). Removing it removes a misleading seam.
- **The Gravity report fossil.** A June 2026 audit JSON was committed (with a `.gitignore` exception) and silently used as
  the HTML report's audit log whenever no live payload was passed, so the report could present a months-old audit as
  current. That is CONSTRAINT #4 in disguise: stale data looking fresh. Now the report says the payload is missing.

## The merge lesson
The branch merged onto main with **no textual conflict** and was still broken: #1237 had added a new test that constructs
`RunContext(build_universe_fn=...)` after this branch was cut. Git only sees overlapping *lines*; a removed field plus a
new caller in a different file is invisible to it. A grep for the removed name across the merged tree found it, and the
test failed exactly as predicted (`TypeError: unexpected keyword argument 'build_universe_fn'`) before the fix.
Rule of thumb: after merging a branch that **removes** an API, grep the merged tree for the removed name before trusting
"merged cleanly".

## Verification
24 touched test files plus the skill-parity, census, liveness, manifest, agent-docs and archive-smoke guards pass; the
full `make local-ci --profile pr` table is in the PR.
