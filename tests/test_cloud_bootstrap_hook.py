"""Tests for ``.claude/hooks/cloud_bootstrap.sh``, the cloud-only SessionStart hook.

Every scenario runs the real script against a throwaway project dir under ``tmp_path`` with a
fake ``uv`` first on PATH (it logs its arguments and, for ``uv venv``, creates a stub
``.venv/bin/python``), so nothing is downloaded and the real repo's ``.venv``/``.env`` are never
touched.

What is pinned here:
  * outside a cloud session (``CLAUDE_CODE_REMOTE`` unset or not ``true``) the script exits 0 and
    does nothing at all: no uv call, no .venv, no .env, nothing appended to ``CLAUDE_ENV_FILE``
    (this is what keeps the Mac workflow unchanged);
  * in a cloud session it creates .venv, installs requirements.txt, writes the stamp, copies
    .env.example to .env and exports VIRTUAL_ENV/PATH;
  * a second run with unchanged dependency files skips the install, a changed requirements file
    reinstalls, and a failed install leaves no stamp so the next session retries;
  * requirements-optional.txt is only installed with ``STOCKPY_CLOUD_INSTALL_OPTIONAL=1``;
  * an existing .env is never overwritten; the script always exits 0;
  * the webapp's node_modules: ``npm ci --prefix webapp`` on the first cloud run, skipped while
    webapp/package.json and package-lock.json are unchanged, rerun when they change, no stamp after
    a failed install, independent of uv, and skipped with ``STOCKPY_CLOUD_SKIP_WEBAPP=1``;
  * ``.claude/settings.json`` wires it as a SessionStart hook on ``startup|resume`` with a timeout
    above Claude Code's 600 s default.
"""

import json
import os
import shutil
import stat
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
SCRIPT = REPO / ".claude" / "hooks" / "cloud_bootstrap.sh"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None or shutil.which("sha256sum") is None,
                                reason="needs bash and sha256sum")

FAKE_UV = r"""#!/bin/bash
echo "$*" >> "$FAKE_UV_LOG"
if [ "$1" = "venv" ]; then
  dir="${@: -1}"
  mkdir -p "$dir/bin"
  printf '#!/bin/sh\nexit 0\n' > "$dir/bin/python"
  chmod +x "$dir/bin/python"
  exit 0
fi
if [ "$1" = "pip" ] && [ -n "${FAKE_UV_FAIL_PIP:-}" ]; then
  exit 1
fi
exit 0
"""


@pytest.fixture()
def project(tmp_path):
    proj = tmp_path / "proj"
    (proj / ".claude" / "hooks").mkdir(parents=True)
    shutil.copy2(SCRIPT, proj / ".claude" / "hooks" / "cloud_bootstrap.sh")
    (proj / "requirements.txt").write_text("pandas==2.0\n")
    (proj / "requirements-optional.txt").write_text("tensorflow\n")
    (proj / ".env.example").write_text("PAPER_TRADING=true\nFRED_API_KEY=\n")
    bindir = tmp_path / "bin"
    bindir.mkdir()
    uv = bindir / "uv"
    uv.write_text(FAKE_UV)
    uv.chmod(uv.stat().st_mode | stat.S_IEXEC)
    return proj, bindir, tmp_path / "uv.log", tmp_path / "claude_env"


def _run(project, *, remote="true", extra=None):
    proj, bindir, uv_log, env_file = project
    env = {k: v for k, v in os.environ.items()
           if k not in ("CLAUDE_CODE_REMOTE", "STOCKPY_CLOUD_INSTALL_OPTIONAL", "STOCKPY_CLOUD_SKIP_WEBAPP")}
    env.update(PATH=f"{bindir}:{env['PATH']}", CLAUDE_PROJECT_DIR=str(proj),
               CLAUDE_ENV_FILE=str(env_file), FAKE_UV_LOG=str(uv_log))
    if remote is not None:
        env["CLAUDE_CODE_REMOTE"] = remote
    env.update(extra or {})
    proc = subprocess.run(["bash", str(proj / ".claude" / "hooks" / "cloud_bootstrap.sh")], cwd=str(proj),
                          env=env, capture_output=True, text=True, timeout=60)
    return proc


def _uv_calls(project):
    log = project[2]
    return log.read_text().splitlines() if log.exists() else []


@pytest.mark.parametrize("remote", [None, "", "false", "1", "TRUE"])
def test_noop_outside_cloud(project, remote):
    proj, _, _, env_file = project
    proc = _run(project, remote=remote)
    assert proc.returncode == 0
    assert proc.stdout == "" and proc.stderr == ""
    assert _uv_calls(project) == []
    assert not (proj / ".venv").exists()
    assert not (proj / ".env").exists()
    assert not env_file.exists()


def test_cloud_first_run_builds_everything(project):
    proj, _, _, env_file = project
    proc = _run(project)
    assert proc.returncode == 0, proc.stderr
    calls = _uv_calls(project)
    assert calls[0].startswith("venv --seed --python 3.12")
    assert any("pip install" in c and "-r requirements.txt" in c for c in calls)
    assert not any("requirements-optional.txt" in c for c in calls)
    assert any(c.endswith("pytest pytest-xdist") for c in calls)
    stamp = (proj / ".venv" / ".cloud_bootstrap.sha256").read_text()
    assert "requirements.txt" in stamp and ".claude/hooks/cloud_bootstrap.sh" in stamp
    assert (proj / ".env").read_text() == (proj / ".env.example").read_text()
    exports = env_file.read_text()
    assert f'export VIRTUAL_ENV="{proj}/.venv"' in exports
    assert f'export PATH="{proj}/.venv/bin:$PATH"' in exports


def test_second_run_skips_install_until_deps_change(project):
    proj = project[0]
    _run(project)
    first = len(_uv_calls(project))
    proc = _run(project)
    assert proc.returncode == 0
    assert len(_uv_calls(project)) == first, "unchanged deps must not reinstall"
    assert "unchanged" in proc.stderr

    (proj / "requirements.txt").write_text("pandas==2.1\n")
    _run(project)
    new_calls = _uv_calls(project)[first:]
    assert any("-r requirements.txt" in c for c in new_calls)
    assert not any(c.startswith("venv") for c in new_calls), "existing .venv is reused"


def test_failed_install_leaves_no_stamp_and_retries(project):
    proj = project[0]
    proc = _run(project, extra={"FAKE_UV_FAIL_PIP": "1"})
    assert proc.returncode == 0
    assert not (proj / ".venv" / ".cloud_bootstrap.sha256").exists()
    before = len(_uv_calls(project))
    _run(project)
    assert any("-r requirements.txt" in c for c in _uv_calls(project)[before:])
    assert (proj / ".venv" / ".cloud_bootstrap.sha256").exists()


def test_optional_requirements_are_opt_in(project):
    _run(project)
    before = len(_uv_calls(project))
    _run(project, extra={"STOCKPY_CLOUD_INSTALL_OPTIONAL": "1"})
    new_calls = _uv_calls(project)[before:]
    assert any("-r requirements-optional.txt" in c for c in new_calls), "switch change must reinstall"


def test_existing_env_is_never_overwritten(project):
    proj = project[0]
    (proj / ".env").write_text("FRED_API_KEY=real\n")
    _run(project)
    assert (proj / ".env").read_text() == "FRED_API_KEY=real\n"


def test_missing_uv_or_project_dir_still_exits_zero(project, tmp_path):
    proc = _run(project, extra={"CLAUDE_PROJECT_DIR": str(tmp_path / "nope")})
    assert proc.returncode == 0
    proc = _run(project, extra={"PATH": "/usr/bin:/bin"})
    assert proc.returncode == 0


def test_session_start_hook_is_wired():
    settings = json.loads((REPO / ".claude" / "settings.json").read_text())
    entries = settings["hooks"]["SessionStart"]
    hooks = [h for e in entries if e.get("matcher") == "startup|resume" for h in e["hooks"]]
    cmds = [h for h in hooks if "/.claude/hooks/cloud_bootstrap.sh" in h.get("command", "")]
    assert len(cmds) == 1
    assert cmds[0]["type"] == "command"
    assert cmds[0]["timeout"] > 600



# ── webapp node_modules (step 6) ─────────────────────────────────────────────

FAKE_NPM = r"""#!/bin/bash
echo "$*" >> "$FAKE_NPM_LOG"
if [ -n "${FAKE_NPM_FAIL:-}" ]; then
  exit 1
fi
if [ "$1" = "ci" ]; then
  rm -rf webapp/node_modules
  mkdir -p webapp/node_modules/.bin
fi
exit 0
"""


@pytest.fixture()
def webapp_project(project, tmp_path):
    proj, bindir, _, _ = project
    (proj / "webapp").mkdir()
    (proj / "webapp" / "package.json").write_text('{"name": "webapp"}\n')
    (proj / "webapp" / "package-lock.json").write_text('{"lockfileVersion": 3}\n')
    npm = bindir / "npm"
    npm.write_text(FAKE_NPM)
    npm.chmod(npm.stat().st_mode | stat.S_IEXEC)
    return project, tmp_path / "npm.log"


def _run_web(webapp_project, **kw):
    project, npm_log = webapp_project
    extra = {"FAKE_NPM_LOG": str(npm_log), **(kw.pop("extra", None) or {})}
    return _run(project, extra=extra, **kw)


def _npm_calls(webapp_project):
    log = webapp_project[1]
    return log.read_text().splitlines() if log.exists() else []


def _wstamp(webapp_project):
    return webapp_project[0][0] / "webapp" / "node_modules" / ".cloud_bootstrap.sha256"


def test_webapp_first_run_installs_and_stamps(webapp_project):
    proc = _run_web(webapp_project)
    assert proc.returncode == 0, proc.stderr
    assert _npm_calls(webapp_project) == ["ci --prefix webapp --no-audit --no-fund"]
    stamp = _wstamp(webapp_project).read_text()
    assert "webapp/package-lock.json" in stamp and "webapp/package.json" in stamp


def test_webapp_second_run_skips_until_lockfile_changes(webapp_project):
    _run_web(webapp_project)
    proc = _run_web(webapp_project)
    assert len(_npm_calls(webapp_project)) == 1, "unchanged lockfile must not reinstall"
    assert "webapp dependencies unchanged" in proc.stderr
    (webapp_project[0][0] / "webapp" / "package-lock.json").write_text('{"lockfileVersion": 3, "x": 1}\n')
    _run_web(webapp_project)
    assert len(_npm_calls(webapp_project)) == 2


def test_webapp_missing_node_modules_reinstalls_even_with_a_matching_stamp(webapp_project):
    _run_web(webapp_project)
    shutil.rmtree(webapp_project[0][0] / "webapp" / "node_modules")
    _run_web(webapp_project)
    assert len(_npm_calls(webapp_project)) == 2


def test_webapp_failed_install_leaves_no_stamp_and_retries(webapp_project):
    proc = _run_web(webapp_project, extra={"FAKE_NPM_FAIL": "1"})
    assert proc.returncode == 0
    assert not _wstamp(webapp_project).exists()
    _run_web(webapp_project)
    assert len(_npm_calls(webapp_project)) == 2 and _wstamp(webapp_project).exists()


def test_webapp_step_runs_without_uv(webapp_project, tmp_path):
    npm_only = tmp_path / "npm_only"
    npm_only.mkdir()
    shutil.copy2(webapp_project[0][1] / "npm", npm_only / "npm")
    proc = _run_web(webapp_project, extra={"PATH": f"{npm_only}:/usr/bin:/bin"})
    assert proc.returncode == 0
    assert _npm_calls(webapp_project) == ["ci --prefix webapp --no-audit --no-fund"]
    assert "uv not found" in proc.stderr


def test_webapp_step_can_be_skipped_and_is_a_noop_outside_cloud(webapp_project):
    _run_web(webapp_project, extra={"STOCKPY_CLOUD_SKIP_WEBAPP": "1"})
    _run_web(webapp_project, remote=None)
    assert _npm_calls(webapp_project) == []
