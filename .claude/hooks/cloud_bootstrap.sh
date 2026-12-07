#!/bin/bash
# Stockpy SessionStart hook: build or sync .venv in Claude Code CLOUD sessions only.
#
# Wired in .claude/settings.json (SessionStart, matcher "startup|resume", timeout 900 s).
# Cloud sessions start from a fresh clone, so the Mac's .venv and .env are not there; this
# script recreates the .venv the way ./setup.sh does on the Mac (uv, Python 3.12 from
# .python-version, `--seed` so `pip` exists inside it) and gives the session a safe .env.
#
# On the Mac (and any other local machine) CLAUDE_CODE_REMOTE is never "true", so the script
# exits at the first check: it never touches the Mac's .venv, .env, launchd jobs or daemon.
#
# What it does in a cloud session:
#   1. create .venv with uv on Python 3.12 (falls back to uv's default Python);
#   2. reinstall only when the sha256 stamp of the dependency files (requirements*.txt,
#      pyproject.toml, uv.lock, when present) or of this script changes;
#      `uv sync --frozen` if a uv.lock exists, else `uv pip install -r` for requirements.txt
#      (and requirements-dev.txt if one is ever added). requirements-optional.txt (TensorFlow,
#      the CNN-LSTM model) stays opt-in as in ./setup.sh: set STOCKPY_CLOUD_INSTALL_OPTIONAL=1
#      in the environment's variables to install it too;
#   3. make sure pytest and pytest-xdist are present (requirements.txt already pins them);
#   4. copy .env.example to .env when .env is missing (non-secret defaults only: every
#      credential in .env.example is blank, PAPER_TRADING=true, ADVISORY_ONLY=true,
#      ROBINHOOD_EXECUTION_MODE=off);
#   5. append PATH and VIRTUAL_ENV exports to $CLAUDE_ENV_FILE so every later command in the
#      session uses .venv;
#   6. install the Pilots PWA's node_modules (`npm ci --prefix webapp`) when they are missing or
#      webapp/package.json, webapp/package-lock.json or this script changed (own stamp,
#      webapp/node_modules/.cloud_bootstrap.sha256; `npm ci` deletes node_modules first, so a
#      failed install leaves no stamp and the next session retries). Independent of uv. The
#      quick local-CI gate's webapp-typecheck/test/build steps ERROR without node_modules, and
#      worktrees symlink webapp/node_modules to this checkout's. STOCKPY_CLOUD_SKIP_WEBAPP=1
#      skips it.
#
# It always exits 0: a failed install leaves no stamp (so the next session retries) and the
# session still starts. Output goes to stderr with a [cloud-bootstrap] prefix.
#
# Running tests in the cloud VM (4 vCPU, 16 GB): the offline suite takes about 8.5 minutes at
# `-n 4`, and only the proxy-blocked network tests fail there. `-n 3` leaves one core for
# Claude Code and the OS and is the safer choice while other work runs in the same session.
# Test configuration itself (pytest.ini, Makefile, scripts/local_ci.py) is unchanged.

if [ "${CLAUDE_CODE_REMOTE:-}" != "true" ]; then
  exit 0
fi

log() {
  echo "[cloud-bootstrap] $*" >&2
}

cd "${CLAUDE_PROJECT_DIR:-}" 2>/dev/null || { log "CLAUDE_PROJECT_DIR not set or missing; skipping"; exit 0; }

# Webapp dependencies (step 6). A function so it runs whether or not uv exists below.
webapp_deps() {
  [ "${STOCKPY_CLOUD_SKIP_WEBAPP:-0}" = "1" ] && return 0
  [ -f webapp/package-lock.json ] || return 0
  if ! command -v npm >/dev/null 2>&1; then
    log "npm not found on PATH; skipping webapp node_modules"
    return 0
  fi
  local wstamp="webapp/node_modules/.cloud_bootstrap.sha256" want
  want="$(sha256sum .claude/hooks/cloud_bootstrap.sh webapp/package.json webapp/package-lock.json 2>/dev/null)"
  if [ -d webapp/node_modules ] && [ -f "$wstamp" ] && [ "$want" = "$(cat "$wstamp")" ]; then
    log "webapp dependencies unchanged since last install; skipping"
    return 0
  fi
  log "npm ci --prefix webapp"
  if npm ci --prefix webapp --no-audit --no-fund >&2; then
    printf '%s\n' "$want" > "$wstamp" || rm -f "$wstamp"
    log "webapp dependencies installed"
  else
    rm -f "$wstamp"
    log "npm ci failed; no stamp written, the next session retries"
  fi
}
webapp_deps

if ! command -v uv >/dev/null 2>&1; then
  log "uv not found on PATH; skipping .venv setup"
  exit 0
fi

export UV_LINK_MODE=copy

VENV_DIR=".venv"
VENV_PY="$VENV_DIR/bin/python"
STAMP="$VENV_DIR/.cloud_bootstrap.sha256"
SELF=".claude/hooks/cloud_bootstrap.sh"

# Files whose content decides what gets installed. A change to any of them (or to this
# script, or to the optional-deps switch) invalidates the stamp.
DEP_FILES=()
for f in requirements*.txt pyproject.toml uv.lock; do
  [ -f "$f" ] && DEP_FILES+=("$f")
done

# 1) Create the venv on Python 3.12 if it doesn't exist yet.
if [ ! -x "$VENV_PY" ]; then
  log "creating $VENV_DIR (Python 3.12)"
  uv venv --seed --python 3.12 "$VENV_DIR" >&2 \
    || uv venv --seed "$VENV_DIR" >&2 \
    || { log "uv venv failed; skipping"; exit 0; }
  rm -f "$STAMP"
fi

write_stamp() {
  # One line per file (sha256sum format) plus the optional-deps switch, so `--check`
  # alone is not enough: compare the whole stamp text instead.
  sha256sum "$SELF" "${DEP_FILES[@]}" 2>/dev/null
  echo "optional=${STOCKPY_CLOUD_INSTALL_OPTIONAL:-0}"
}

# 2) Reinstall only when the dependency files (or this script) changed.
if [ -f "$STAMP" ] && [ "$(write_stamp)" = "$(cat "$STAMP")" ]; then
  log "dependencies unchanged since last install; skipping"
else
  rm -f "$STAMP"
  install_ok=1

  if [ -f uv.lock ]; then
    log "uv sync --frozen"
    uv sync --frozen >&2 || install_ok=0
  else
    for req in requirements.txt requirements-dev.txt; do
      if [ -f "$req" ]; then
        log "installing $req"
        uv pip install --python "$VENV_PY" -r "$req" >&2 || install_ok=0
      fi
    done
    if [ "${STOCKPY_CLOUD_INSTALL_OPTIONAL:-0}" = "1" ] && [ -f requirements-optional.txt ]; then
      log "installing requirements-optional.txt"
      uv pip install --python "$VENV_PY" -r requirements-optional.txt >&2 || install_ok=0
    fi
  fi

  # Parallel test runner (already pinned in requirements.txt; a no-op when satisfied).
  uv pip install --python "$VENV_PY" pytest pytest-xdist >&2 || install_ok=0

  if [ "$install_ok" -eq 1 ]; then
    write_stamp > "$STAMP" || rm -f "$STAMP"
    log "dependencies installed"
  else
    log "an install step failed; no stamp written, the next session retries"
  fi
fi

# 3) Give cloud sessions a safe .env if the repo ships a template.
if [ ! -f .env ] && [ -f .env.example ]; then
  cp .env.example .env && log "created .env from .env.example"
fi

# 4) Put the venv first on PATH for every command Claude runs this session.
if [ -n "${CLAUDE_ENV_FILE:-}" ]; then
  {
    echo "export VIRTUAL_ENV=\"$CLAUDE_PROJECT_DIR/$VENV_DIR\""
    echo "export PATH=\"$CLAUDE_PROJECT_DIR/$VENV_DIR/bin:\$PATH\""
  } >> "$CLAUDE_ENV_FILE"
fi

exit 0
