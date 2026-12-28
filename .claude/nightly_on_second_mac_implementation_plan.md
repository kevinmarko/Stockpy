# Nightly run on a second Mac: update step and status panel

Requested by the operator 2026-12-28 ("Make the update-step and status-panel changes"), after two nights in a
row (12-26, 12-27) were deferred on the 16 GB Mac mini for lack of free memory.

## Problem
1. `scripts/nightly_local_ci.sh` never pulls. Deploys keep the mini's checkout current; a second Mac has none,
   so it would keep testing old code.
2. The Testing health strip reads the serving Mac's own files, so a run elsewhere would not show.

## Design
- **Two settings in the second Mac's installed plist.** They describe a machine's role, not a feature waiting for
  a flip: turning the update on for the mini would deploy unchecked code to the live app. The mini is unchanged.
- **Update** (`scripts/nightly_ci_update.py`): fetch, fast-forward only, install changed requirements. Refuses on
  anything unexpected; a failure is a red night with no test run, never a pass on old code.
- **Report** (`scripts/nightly_ci_report.py`): one JSON object over ssh with a key bound to one receiving script.
  Considered and rejected: a commit or branch on GitHub (nightly noise in history, needs push access), a new Pilots
  API write endpoint (needs a shared token and a new write path), a shared cloud folder (a sync delay reads as stale).
- **Panel** (`pilots/testing_health.py`): validates every field, shows the newest run that really ran, names the other.

## Documentation
RUNBOOK 5.1b (setup), `docs/architecture/{observability-and-apis,testing,webapp-and-gui}.md`, `merge-pr-flow` skill.
CLAUDE.md is unchanged: the rule (one full suite a night on main) is the same.

## Verification
`tests/test_nightly_ci_second_mac.py`, the existing nightly and testing-health tests, `--profile quick`, browser check.
