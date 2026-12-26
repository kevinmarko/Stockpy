# Walkthrough: raise the filelock and transformers floors

## Changes
* `requirements.txt`: `filelock>=4.3.0` (was 4.2.1), `transformers>=5.25.0` (was 5.10.0).
* `tests/test_pilots_lab_scoreboard.py`: the price-check test now closes its SQLite connection. It was red on `main`
  from #1803 (`test_sqlite_connection_closed_guard.py`), so this PR's first full run failed on it.

## Verification
* `pip-audit` on the two floor versions: no known vulnerabilities. Both requirement files resolve together.
* Full `make local-ci` on `a71f7f8` (main at #1804 merged in): lint, webapp typecheck / test (2779) / build, bandit,
  pip-audit, offline (29122 passed, 30 skipped), coverage (87%), slow (74) all PASS; ml-audit skipped (no watched path).
* Commits after `a71f7f8` change only these `.claude/` notes.

## Not covered
The network-marked tests (nightly only).
