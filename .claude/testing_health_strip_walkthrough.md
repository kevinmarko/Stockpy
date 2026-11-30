# Testing health strip — walkthrough (PR 1, branch `testing-health-strip`)

## What changed

**`scripts/lab_scheduler.py`.** After every real pass `main` writes
`OUTPUT_DIR/lab_studies/lab_scheduler_last_pass.json`: `started_at`, `finished_at` (wall clock,
UTC), `exit_code` (1 when any event is `error`, the same rule as the process exit code) and the
pass's events (`Event.as_dict()`). `write_last_pass` writes through `tempfile.mkstemp` in the same
directory and `os.replace`; a failed write logs a warning and never fails the pass. Not written by
`--dry-run`, `--release-short` or a pass that finds the lock held. A pass that raises still writes
a record (`exit_code: 1`, plus a `scheduler` / `error` event naming the exception) and re-raises.

**`pilots/testing_health.py`** (new) builds the `GET /system/testing-health` payload from five
sources, each degrading alone (`sources[name] = {ok, reason}`):

- `nightly_ci`: `<LOCAL_DATA_ROOT>/logs/nightly_ci/last_status`, regex
  `^(\d{8})_(\d{6}) exit=(\d+|deferred) log=(.+)$` (the two `echo` lines at
  `nightly_local_ci.sh:121,125`). exit 0 ok, non-zero bad, `deferred` warn, missing / malformed
  unknown. The age is the file's mtime (the stamp has no zone). The run log is read only when its
  resolved path is inside `logs/nightly_ci/` (last 256 KB) and its last `== summary` block parsed:
  rows `"   <id>  <STATUS> <secs>s"` and the verdict `== FAILED: a, b` / `== all selected steps
  passed`. In progress = the newest `nightly_ci_*.log` is newer than `last_status` and has no
  `nightly local CI: end` line. `settings_artifacts_status` lines (`exit=N` or `skipped (why)`).
  A passing run older than 36 h is `warn`.
- `track_record`: `pilots.readiness.cached_readiness()["freeze"]`.
- `lab_scheduler`: the new record; counts per kind; attention rows for held / error /
  sleeves_paused / sleeves_error; bad on a non-zero exit or an error, warn on held or paused or a
  pass older than 96 h; before a record exists, only the last `at` of `lab_guards_log.jsonl`.
- `experiment_steps`: `pilots.cycle_steps.last_cycle()` filtered to `rule_shadow`, `forward_test`,
  `module_sleeves`, `rule_arm_sleeves`, `lab_sleeves` (the `name`s in `pipeline/production_steps.py`).
- `batch_review`: the newest `batch_review_<N>_fixes_<YYYY>_<MM>.md`; the H1 number and date,
  `raised\s+(\d+)\s+findings` (in doc 13 it spans a line break), distinct `| brNNN |` table ids
  (18 in doc 13: br015 is only named in prose), and the footer for `open`.

No-peek: an event `detail` is copied only for `held`, `waiting`, `error`, `coverage_frozen`. A
`read_frozen` detail carries d_t and p (`read_summary`), `guards` the Holm/lottery result,
`sleeves_paused` the stop reasons (drawdown values), so those are counted and dropped. Paths are
never passed on.

**API.** `GET /system/testing-health`, fail-open read tier, lazy import, the fallback shape with
`error` on any failure.

**Webapp.** `TestingHealthStrip` (own `useApi`, no polling) with four tiles (compact drops the
track-record tile) and, on the full variant, the experiment-steps line. Dots: the cockpit
`StateDot` (green / red / grey "?") plus an amber "!" for warn. Nulls render "—".

## Where the real code differed from the plan

- The nightly profile has one step, `nightly` (`local_ci.py --list --profile nightly`); there is no
  `pytest_slow` step id, so the degraded mock uses `failed_steps: ["nightly"]`.
- A sleeve-stage error is emitted as kind `error` with study `sleeves` (`lab_scheduler.py:483`), so
  `sleeves_error` never occurs today; it stays in the attention set for safety.
- `sleeves_paused` events have study `sleeves` (the sleeve id is inside the withheld detail), so
  the strip says "A lab sleeve is paused" without naming it; PR 2 adds the pause read (Q1).
- Added a staleness rule (nightly > 36 h, scheduler > 96 h → warn) so an old pass is never green.
- Added a fourth mock variant, `deferred`.
- Sweep finding sw140, confirmed: `scripts/nightly_local_ci.sh` runs `make local-ci`, and GNU make
  reports a recipe's exit 75 as "Error 75" and exits 2 itself (checked with a one-line Makefile), so
  a deferred night was recorded as `exit=2` (red) and `exit=deferred` could never appear. The
  existing wrapper test missed it because its stub `make` exited 75 directly. Fixed with a 4-line
  change: when make fails and the log has local_ci.py's `== deferred, nothing ran:` line (printed
  only on the EX_DEFERRED path, before any step), RC becomes 75. New tests in
  `tests/test_nightly_local_ci_schedule.py` (stub make printing the marker and exiting 2; a real
  failure through make stays red; the marker string pinned in both files; real GNU make's 75 -> 2
  premise) fail on the old wrapper (2 of them; the rest pin unchanged behaviour).

## Verification

See the PR body for the pytest, vitest, typecheck, `local_ci.py --profile quick` and browser-check
results.
