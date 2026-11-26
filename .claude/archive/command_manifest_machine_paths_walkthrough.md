# Command manifest: machine-independent path defaults — walkthrough

PR: [kevinmarko/Stockpy#1239](https://github.com/kevinmarko/Stockpy/pull/1239) · Plan: `.claude/command_manifest_machine_paths_implementation_plan.md`

## What was wrong
`cli_introspect/command_manifest.json` held `/Users/kevinlee/Stockpy-live/.claude/worktrees/agent-af2363feaa6d7e652/output`
as the `--output-dir` default of `daily_briefing.py` and `track_record_status.py`. Both scripts default to
`_REPO_ROOT / "output"`. argparse evaluates that when the parser is built, and `cli_introspect` records
`action.default` verbatim. The webapp Commands form pre-fills every default and sends it back as an argument, so
a run from the form pointed at a directory that no longer existed.

## How it works now
1. **Build** (`scripts/build_command_manifest.py`):
   - Every introspection child runs with `OUTPUT_DIR` and `LOCAL_DATA_ROOT` set to sentinel temp directories,
     passed through `capture_command(env_overrides=...)`. A real shell variable outranks `.env` and the runtime-flags
     store, so the sentinels always take effect.
   - `cli_introspect/path_tokens.py::tokenize_manifest` then rewrites each absolute default under a known root to
     `<OUTPUT_DIR>`, `<LOCAL_DATA_ROOT>`, `<REPO_ROOT>` or `~`. The longest matching root wins, matched on whole path
     components.
   - Why sentinels: without them, a machine whose real `OUTPUT_DIR` is `<repo>/output` couldn't tell
     `settings.OUTPUT_DIR` apart from `_REPO_ROOT / "output"`, so the file would still vary with each machine's setup.
2. **Serve** (`pilots/commands.py::command_manifest`):
   - `expand_manifest` turns tokens back into this server's real paths: `settings.OUTPUT_DIR`,
     `settings.LOCAL_DATA_ROOT`, the repo root, and `Path.home()`.
   - A root it can't resolve becomes `None`, never a literal token, so the script falls back to its own default.

## Verification
- **Regenerated manifest:** only the two `--output-dir` lines changed, both now `<REPO_ROOT>/output`.
- **Second "machine":** a copy of the tree at another path, rebuilt with a different `HOME`, `LOCAL_DATA_ROOT` and
  `OUTPUT_DIR=<repo>/output`, came out byte-identical apart from `generated_at`.
- **New freshness tests:** they fail on the old manifest and name both offending lines.
- **Live check:** under `uvicorn api.pilots_api:app`, `GET /commands` returns `/home/user/Stockpy/output` for both
  options.
- **First `make local-ci`: 4 offline failures, all caused by this change.**
  - `test_pilots_read_helpers_stay_dependency_light[commands]`: the new `cli_introspect` import wasn't on the
    allowlist. I added a per-module allowance, plus `test_cli_introspect_package_stays_stdlib_only` to enforce that
    the import stays stdlib.
  - Three settings census/liveness freshness tests: they count production files and `settings.X` reads. One new file
    (396 → 397) and four new reads (886 → 890) made the committed reports stale, so I regenerated them. Raw
    `os.environ` reads stayed at 2.
- **Second `make local-ci`, on head `86d1dcd`:** all 11 steps passed.

| step | result |
|---|---|
| lint | PASS 0.1s |
| offline | PASS 566.9s (15839 passed, 29 skipped) |
| coverage | PASS 5.9s |
| slow | PASS 86.8s (53 passed) |
| webapp-typecheck | PASS 18.9s |
| webapp-test | PASS 133.0s (2217 passed) |
| webapp-build | PASS 22.1s |
| bandit | PASS 12.2s |
| pip-audit | PASS 15.9s |
| ml-audit | PASS 7.9s |
| ml-lookahead | PASS 372.0s (90 passed) |

## Follow-up (separate task)
`daily_briefing.py` and `track_record_status.py` should default to `settings.OUTPUT_DIR`, not `<repo>/output`. On a
`LOCAL_DATA_ROOT` install they currently read the wrong directory unless `--output-dir` is passed. Once that lands,
the manifest records `<OUTPUT_DIR>` and the reader serves the real setting with no further changes.
