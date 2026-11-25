# A test created the real `~/.stockpy_local` through `Settings.model_construct()` (2026-11-25)

**Status: fixed (test-only, 2026-11-25).** No file was written into the real data root.

## Symptom

After every full offline run (`make ci`), the machine had an empty
`~/.stockpy_local/output` directory, even where none existed before the run (a fresh
checkout, a cloud session). On the operator's Mac the root already exists, so the
same leak there was invisible.

## Root cause

The root `conftest.py` keeps the suite out of the real data root by setting
`LOCAL_DATA_ROOT` and `OUTPUT_DIR` as environment variables before any import.
`Settings()` reads them. `Settings.model_construct()` does not: it skips every
settings source, including the environment, so `LOCAL_DATA_ROOT` is the field
default, the real `~/.stockpy_local`.

`tests/test_paper_pipeline_regime_skip.py::test_entry_rule_off_values_are_valid_settings`
built such an instance and called `Settings.__pydantic_validator__.validate_assignment`
on it. Assignment validation re-runs the model's `after` validators, and
`Settings._derive_local_data_root_paths` `mkdir`s `LOCAL_DATA_ROOT` and, with
`OUTPUT_DIR` unset, `LOCAL_DATA_ROOT/output`.

Found with a throwaway pytest plugin that wrapped `Path.mkdir` / `os.makedirs` and
logged `PYTEST_CURRENT_TEST` plus a stack trace for any path under the real root.
That was the only test that hit it.

Three other tests used the same `model_construct()` + `validate_assignment` pattern
(`tests/test_fundamentals_bottlenecks_2026_11_24.py`, two in
`tests/test_hmm_regime_calibration.py`). They validate values that are refused, so
the field validator raised before the model validator ran. They were one relaxed
validator away from the same leak.

## Fix

- All four sites validate on `settings.model_copy()`: a copy of the
  conftest-redirected singleton. `validate_assignment` changes only the copy.
- `tests/test_no_bare_settings_model_construct_in_tests.py`: an AST guard that fails
  on any `Settings.model_construct(...)` in `tests/` without its own
  `LOCAL_DATA_ROOT=`, with a self-test that it flags the leaked shape.
- `conftest.py` `pytest_sessionstart` / `pytest_sessionfinish` (controller only):
  where the real root did not exist when the run started, a run that creates it
  fails and lists what it created. This catches any other way in, not only
  `model_construct()`.

## Limits

The session-finish check cannot see a leak on a machine where the real root already
exists (the operator's Mac): it cannot tell a new entry from a live one there. The
AST guard covers the known mechanism everywhere; the session check covers new
mechanisms on fresh machines (cloud sessions, a new checkout). A process outside
pytest that creates the root during a run (a daemon starting on the same machine)
would trip the check falsely; its message says to remove the folder and run again.

`make local-ci` is one such case by design: `scripts/local_ci.py` imports the real `settings` to
place its machine-wide suite lock under `LOCAL_DATA_ROOT/locks/`, which creates the root (and its
`output/`) before pytest starts. So under `make local-ci` the session check never fires; under plain
`make ci` / `pytest` on a fresh machine it does. The AST guard runs in both.
