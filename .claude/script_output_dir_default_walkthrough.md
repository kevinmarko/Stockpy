# Walkthrough: `daily_briefing.py` / `track_record_status.py` default to `settings.OUTPUT_DIR`

## Problem
Both scripts defined `_DEFAULT_OUTPUT_DIR = _REPO_ROOT / "output"` and used it as the
`--output-dir` argparse default and as the default of their library functions
(`generate_briefing`, `write_briefing`, `build_status`). The daemon writes
`state_snapshot.json`, `dead_letter.json`, `history/`, `decision_log.jsonl` and
`heartbeat.txt` to `settings.OUTPUT_DIR` (`<LOCAL_DATA_ROOT>/output`, default
`~/.stockpy_local/output`). So on the live layout a plain run read an empty or stale repo
folder. Two concrete effects:

- `deploy/crontab.txt` runs `scripts/daily_briefing.py` with no `--output-dir`.
- The Reports screen (`pilots/reports.py`) lists `briefing_*.md` from `settings.OUTPUT_DIR`,
  so a briefing written to the repo's `output/` never appeared there.

Same bug class as `shared/dead_letter.py` (#1231) and
`docs/known_issues/execution_queue_panel_repo_relative_path.md`.

## Fix
Each script has `_resolve_default_output_dir()`, a copy of `shared/dead_letter.py`'s
pattern:
- it imports `settings` lazily, so the module stays import-light (`pilots/readiness.py`
  imports `track_record_status` inside the API process);
- it returns `Path(settings.OUTPUT_DIR)`, resolved at call time;
- if `settings` cannot be imported it falls back to `<repo>/output` (the old default;
  repo-anchored, never CWD-relative) and logs a WARNING;
- it never raises.

Library functions take `output_dir: Optional[Path] = None` and resolve the default when
called. The argparse default is `str(_resolve_default_output_dir())`, computed in `main()`.
Help text and module docstrings say `settings.OUTPUT_DIR`.

Callers passing a path explicitly are unchanged. `scripts/step5_4_verify_cycle.py`
(`make verify`) passes `settings.OUTPUT_DIR` itself; only its stale docstring changed.

## Manifest
`python scripts/build_command_manifest.py` was rerun. The diff is the two `--output-dir`
help strings and defaults, plus `generated_at`. The default is still an absolute,
machine-specific path (this time `/root/.stockpy_local/output` from the build container
instead of `/Users/kevinlee/.../output`). The machine-independent path-token work
(`cli_introspect/path_tokens.py`, branch `fix-command-manifest-machine-paths`) is not
on `origin/main` and the branch is not on the remote. Neither
`tests/test_command_manifest_freshness.py::test_manifest_path_tokens_are_ones_the_reader_can_expand`
nor `tests/test_pilots_commands.py::test_committed_manifest_output_dir_defaults_are_served_as_real_paths`
exists yet. Once that work lands, regenerating should turn these two defaults into
`"<OUTPUT_DIR>"`; those tests' assertions need updating then.

## Tests
- `tests/test_daily_briefing.py` (new; the name the PostToolUse hook maps the script to).
- `tests/test_track_record_status.py::TestDefaultOutputDir` (new class).

They cover:
- the default equals `settings.OUTPUT_DIR` and is not the repo's `output/`;
- a patched `settings.settings.OUTPUT_DIR` is followed at call time;
- no-argument library calls and a command-line run without `--output-dir` read and
  write there;
- an explicit `--output-dir` still wins;
- the fallback works when `settings` cannot be imported.

With the old scripts restored, 10 of the 11 new tests fail. The one that passes is
"explicit path still wins", which should pass on both versions.

## Docs
- `docs/known_issues/execution_queue_panel_repo_relative_path.md`: dated update; README row
  updated to match.
- `docs/architecture.md`: the briefing path in the diagram.
- `docs/RUNBOOK.md` §5.2: says where `track_record_status.py` reads.
