# Nightly run: coverage floor and pip-audit (2026-12-26)

## Problem

`CLAUDE.md` says the nightly run is the full suite, coverage and `pip-audit`. The `nightly`
profile of `scripts/local_ci.py` ran one step, plain `pytest`. Under the tiered pre-merge gate
(targeted tests plus `--profile quick`), neither check ran before a runtime PR merged or
overnight.

## Design

1. `pip-audit` joins the `nightly` profile.
2. The `nightly` pytest step gets `--cov` (same arguments as `offline`), and a new
   `nightly-coverage` step runs `coverage report` after it.
3. `nightly-coverage` depends on the suite having **finished** (pytest exit 0 or 1), not passed
   (`Step.needs_ran`). The run hits live services; one upstream failure must not switch the floor
   off for the night. pytest-cov erases the data file when a run starts, so an earlier run's file
   is never judged.
4. The wrapper appends `~/.local/bin` to `PATH`: uv's installer puts `uvx` there and the timer's
   `PATH` does not have it.
5. Room for coverage's cost: step budget 4 h to 5 h, memory-precheck wait 1 h to 30 min, so the
   latest end stays 02:00.

Alternative not taken: run the offline suite with coverage and the live tests as a second pytest
step. It would judge the floor on exactly the offline set, but needs two collections, two step
budgets inside one time window and the offline step's 180 s per-test limit on a slower machine.

## Documentation

`docs/RUNBOOK.md` §5.1b, `docs/architecture/testing.md`, the plist and wrapper comments, the
`local_ci.py` docstring. `CLAUDE.md` already describes the intended behaviour.
