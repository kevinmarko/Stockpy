# Run the repo-wide guard tests in the quick pre-merge gate

## Why
The runtime tier is "targeted tests plus `make local-ci --profile quick`", and the quick profile runs no offline suite.
A test that scans the whole tree belongs to no changed module, so it could first run at night. On 2026-12-26 `main`
was red on `test_sqlite_connection_closed_guard.py` after a merge.

## Change
* New pytest marker `repo_guard` (`pytest.ini`), put on each test that reads many repository files and asserts a rule.
* New step `repo-guards` in `scripts/local_ci.py`, profile `quick` only: `pytest -m repo_guard tests`
  ("pr" already runs these through `offline`). Full collection: about 30 s, 0.85 GiB, no file list to maintain.
* A guard test that fails when a test file walks the whole tree without the marker (or a stated reason).

## Verification
Tests first (seen failing), planted violations per detector, time the new step, `make local-ci ARGS="--profile quick"`
and the tests of every file that gained a marker.

## Docs
`CLAUDE.md` and `AGENTS.md` (the gate's step list), `docs/RUNBOOK.md` §5.1b, `docs/architecture/testing.md`.
