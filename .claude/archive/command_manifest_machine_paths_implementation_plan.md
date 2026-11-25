# Command manifest: machine-independent path defaults — implementation plan

Branch: `callingallships/amazing-lamport-vai859` · Tier: tooling (cli_introspect / Pilots API reader), allowed under the feature freeze.

## Problem
`cli_introspect/command_manifest.json` recorded two argparse defaults as the build machine's absolute path
(`/Users/kevinlee/Stockpy-live/.claude/worktrees/agent-af2363feaa6d7e652/output`, a deleted worktree).
Root cause: `scripts/daily_briefing.py` and `scripts/track_record_status.py` default `--output-dir` to
`_REPO_ROOT / "output"` — evaluated at parser-build time, so the value depends on where the repo is checked out.
(Not `settings.OUTPUT_DIR`, as first suspected; but a settings-derived default would leak the same way.)

Second-order bug: the webapp Commands form (`webapp/src/components/CommandFormBuilder.tsx`) pre-fills every
default and sends it back as an argument, so it offered the dead directory.

## Design
1. `cli_introspect/path_tokens.py` (new, stdlib only): one token vocabulary — `<OUTPUT_DIR>`, `<LOCAL_DATA_ROOT>`,
   `<REPO_ROOT>`, `~`. `tokenize_*` (longest root first, whole path components, POSIX + Windows) and `expand_*`
   (unknown root → `None`, never a literal token — CONSTRAINT #4).
2. `scripts/build_command_manifest.py`: run each introspection child with `OUTPUT_DIR`/`LOCAL_DATA_ROOT` pointed at
   sentinel temp dirs (shell env beats `.env` and the runtime-flags store), then tokenise. The sentinels make a
   settings-derived default distinguishable from a repo/home-anchored one even on a machine whose real
   `OUTPUT_DIR` is `<repo>/output`; they also keep children's import-time mkdirs out of the real data root.
3. `cli_introspect/capture.py::capture_command`: optional `env_overrides` kwarg for (2).
4. `pilots/commands.py::command_manifest`: expand tokens to the serving machine's real paths for `GET /commands`,
   so the webapp keeps receiving a usable default. No webapp change; the field stays `string | null`.

Rejected: tokenising by value against the *real* `settings.OUTPUT_DIR` in the parent — ambiguous when
`OUTPUT_DIR` is inside the repo, so the output would vary by machine config.

## Tests
- `tests/test_command_manifest_freshness.py`: no `/Users/`, `/home/`, `/root`, drive-letter default; whole-file text
  scan; every token is one the reader expands.
- `tests/test_cli_introspect_path_tokens.py` (new): tokenizer/expander unit tests.
- `tests/test_build_command_manifest.py`: end-to-end through the real subprocess capture (repo-, settings- and
  LOCAL_DATA_ROOT-derived defaults; the `OUTPUT_DIR=<repo>/output` case).
- `tests/test_pilots_commands.py`: reader expansion, unresolvable root → `None`, committed manifest served as real paths.

## Documentation
- `docs/architecture/webapp-and-gui.md` — paragraph on manifest path tokens.
- `docs/architecture/testing.md` — new test file entry.
- No CLAUDE.md/AGENTS.md change (no rule, command or top-level fact changed).

## Out of scope (queued separately)
Making the two scripts default to `settings.OUTPUT_DIR` instead of `<repo>/output` — a script behavior change.
