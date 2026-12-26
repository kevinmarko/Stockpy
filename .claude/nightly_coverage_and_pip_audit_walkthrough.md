# Nightly run: coverage floor and pip-audit: walkthrough (2026-12-26)

## What was wrong

The `nightly` profile ran plain `pytest`. `CLAUDE.md` and `docs/RUNBOOK.md` said it also checked
coverage and ran `pip-audit`; `tests/test_local_ci.py` pinned `nightly == {"nightly"}`. The
exception list added in #1794 was described in terms of a nightly run that never called the audit.

## What changed

- `pip-audit` is in the nightly profile.
- The nightly suite runs with coverage and a new `nightly-coverage` step checks `fail_under`.
  It is judged when pytest finished (exit 0 or 1), skipped with the reason otherwise.
- The wrapper appends `~/.local/bin` to `PATH` so `uvx` is found under launchd.
- Step budget 4 h to 5 h; memory-precheck wait 1 h to 30 min. Latest end is still 02:00.

## Things to know

- The nightly floor covers the whole suite, so it is a little more forgiving than the
  offline-only `coverage` step.
- A per-test timeout kills its worker and loses that worker's coverage data, so a floor failure on
  such a night may be a side effect.
- **A nightly run can now be red because an installed package has a known advisory.** Check first
  with `make local-ci ARGS="--only pip-audit"`. `./setup.sh` does not upgrade a package that still
  satisfies its requirement line.
- **Timing is estimated, not measured, on the Mac.** Coverage made the offline suite 1.65x slower
  on a 4-core Linux box (22.0 min against 13.4 min, two runs each). The Mac's 1-worker nightly
  without coverage took 2 h 46 min on 2026-12-25; the same ratio would be about 4 h 34 min, inside
  the 5 h budget with little room.

## Verification

- New tests seen failing first. They include one real pytest plus pytest-cov run in a temporary
  project: a failing test exits 1 and this run's data replaces an older `.coverage`.
- Six planted faults (floor only when green; floor after an interrupted run; suite not measured;
  no nightly `pip-audit`; floor without a run; `uvx` not on `PATH`): each failed at least one test.
- `--profile quick` passed; 338 targeted tests passed.
- **Not run:** the `nightly` profile end to end (it includes network tests).
