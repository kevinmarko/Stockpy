# Cloud session bootstrap hook — walkthrough

**Goal.** Claude Code cloud sessions start from a fresh clone with no `.venv` and no `.env`. This
change adds the repo side ("Layer 2") of the cloud environment setup: a `SessionStart` hook that
builds them, and does nothing at all on the Mac.

## What changed

| File | Change |
|------|--------|
| `.claude/hooks/cloud_bootstrap.sh` | New. Exits at once unless `CLAUDE_CODE_REMOTE=true`. Creates `.venv` with uv on Python 3.12 (`--seed`, like `./setup.sh`), installs `requirements.txt` (or `uv sync --frozen` if a `uv.lock` ever appears), makes sure pytest + pytest-xdist are present, copies `.env.example` to `.env` when `.env` is missing, appends `VIRTUAL_ENV`/`PATH` exports to `$CLAUDE_ENV_FILE`. Reinstalls only when the sha256 stamp of `requirements*.txt`/`pyproject.toml`/`uv.lock`, the script itself or the optional-deps switch changes. Always exits 0; a failed install writes no stamp so the next session retries. |
| `.claude/settings.json` | `SessionStart` hook, matcher `startup\|resume`, timeout 900 s (Claude Code's default is 600 s). Existing hooks and permissions untouched. |
| `tests/test_cloud_bootstrap_hook.py` | New, offline, ~2 s: fake `uv` on PATH, throwaway project dir. |
| `CLAUDE.md` / `AGENTS.md`, `docs/architecture/testing.md` | One sentence on the hook; test index entry. |

## Decisions that differ from the original draft

- **Location: `.claude/hooks/`, not `scripts/`.** `tests/test_claude_hook_guards.py` requires every
  hook command in `settings.json` to be a `bash "${CLAUDE_PROJECT_DIR:-.}"/.claude/hooks/<x>.sh`
  script, and every script there to be wired and bash-3.2 safe. Following the existing convention
  keeps that guard meaningful instead of carving out an exception.
- **`.env.example` had one bug the hook exposed.** `GRAVITY_REQUIRE_NATIVE=` was blank, and pydantic
  rejects `''` for a bool, so a straight copy to `.env` made `import settings` raise and 37 offline
  tests (every fresh-subprocess import test) fail. It is now `GRAVITY_REQUIRE_NATIVE=false`, the field's
  own default. With the fix, the same 37 pass with the copied `.env`.
- **`.env.example` already existed** (993 lines, every credential blank, `PAPER_TRADING=true`,
  `ADVISORY_ONLY=true`, `ROBINHOOD_EXECUTION_MODE=off`, `DAEMON_AGENTIC_QUEUE_MODE=off`), so it was
  kept (apart from that one line) rather than replaced.
- **`requirements-optional.txt` (TensorFlow) stays opt-in**, as in `./setup.sh`: set
  `STOCKPY_CLOUD_INSTALL_OPTIONAL=1` in the environment's variables to install it.

## Test sizing note

Offline suite in the cloud VM (4 vCPU, 16 GB): about 8.5 min at `-n 4`, only the proxy-blocked network
tests fail; `-n 3` leaves a core for Claude Code. Test configuration is unchanged.
