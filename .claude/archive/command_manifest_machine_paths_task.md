# Command manifest: machine-independent path defaults — task tracker

- [x] Root-cause the absolute paths (repo-anchored `_REPO_ROOT / "output"` defaults, not settings)
- [x] Find consumers of `default` (webapp form pre-fills and re-sends it → needs server-side expansion)
- [x] `cli_introspect/path_tokens.py` tokenizer/expander
- [x] `capture_command(env_overrides=...)`
- [x] Builder: sentinel OUTPUT_DIR/LOCAL_DATA_ROOT for children + tokenise
- [x] `pilots/commands.py` expands tokens for `GET /commands`
- [x] Regenerate manifest (diff = the two `--output-dir` lines only)
- [x] Second-"machine" regeneration (different checkout path, HOME, LOCAL_DATA_ROOT, OUTPUT_DIR=<repo>/output) → byte-identical apart from `generated_at`
- [x] Tests (freshness gate fails on the old manifest, passes on the new)
- [x] Live `GET /commands` check via uvicorn
- [x] Docs (`webapp-and-gui.md`, `testing.md`)
- [x] PR opened ([kevinmarko/Stockpy#1239](https://github.com/kevinmarko/Stockpy/pull/1239))
- [x] First `make local-ci`: 4 offline failures (pilots import allowlist; settings census/liveness artifacts) → fixed
- [x] Second `make local-ci`: all 11 steps green
