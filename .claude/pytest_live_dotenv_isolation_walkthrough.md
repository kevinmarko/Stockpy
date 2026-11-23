# pytest_live_dotenv_isolation walkthrough (2026-11-23)

Task: `make verify` from the main checkout (real `.env`) failed 22 tests that pass in a worktree.
Cause and fix: `docs/known_issues/pytest_loads_live_dotenv_2026_11.md`.

- `tests/_empty_dotenv.py` (new): wraps python-dotenv `DotEnv._get_stream` so the repo `.env` reads empty.
- `conftest.py`: installs it before the first `settings` import.
- `tests/fixtures/forecast_backfill_partial_export_kill_script.py`: installs it (own subprocess, no conftest).
- First attempt (empty temp file as `env_file` + re-pointed `ENV_PATH`) broke 4 anchor-pinning tests and
  left `Settings()` poisoned via `load_dotenv` into `os.environ`; replaced by the stream wrapper.

Verified with the live `.env` symlinked into the worktree (read-only; removed afterwards): the 22 target
tests + neighbours (694 passed), `make ci` (17437 passed, 16 skipped), then `make local-ci` without it.
