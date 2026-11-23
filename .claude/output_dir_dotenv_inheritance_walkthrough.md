# Walkthrough: inherited live OUTPUT_DIR in test runs (2026-11-23)

Full write-up: `docs/known_issues/output_dir_inherited_from_dotenv_parent_2026_11.md`.

## Evidence
- Mac `~/.stockpy_local/output/daemon.json` named pid 22579, `state: stopped`, `port: 1`,
  started and stopped 1.6 ms apart at 15:34:30 UTC. The real daemon was pid 3215 (started 09:32 local).
- Port 1 is the conftest's `ORCHESTRATOR_API_PORT`; `run_forever(60)` matches `interval_seconds: 60`.

## Changes
1. `conftest.py`: an inherited `OUTPUT_DIR` survives only if its basename starts with
   `stockpy_test_output_`; anything else (for example `.env`'s value exported by `load_dotenv()` in a
   parent process) is replaced with a fresh temp dir.
2. `tests/test_orchestrator_daemon.py`: the terminal-write-failure test patched `Path.replace`, but
   `atomic_write_json` uses `os.replace`, so the write never failed and left a real `daemon.json`.
   It now patches `reporting.atomic_write.os.replace`, pins `settings.OUTPUT_DIR` to its own temp
   dir, and asserts no `daemon.json` remains.
3. `tests/test_output_dir_test_isolation.py`: runs the real conftest in a child with an inherited
   OUTPUT_DIR and checks both the replace and the keep cases.

## Verification
- Old code + scratch "live" dir: `daemon.json` with port 1 appeared. New code: dir stays empty.
- New isolation test: 1 failed on the old conftest, 4 passed on the new one.
- Targeted tests and `make local-ci` results are in the PR.

## Not changed
- No runtime code, no settings, no defaults. The live daemon.json is fixed by the next daemon restart
  (operator's call; the daemon runs queue mode `primary`).
