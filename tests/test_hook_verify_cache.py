"""Behavioural tests for the Claude Code verification hooks:

* ``.claude/hooks/verify_targeted_tests.sh`` (PostToolUse, non-blocking, runs after every edit)
* ``.claude/hooks/verify_before_stop.sh``    (Stop, the blocking gate, max 2 blocks per session)
* ``.claude/hooks/_verify_lib.sh``           (mapping, pass cache, interpreter resolution)

Every scenario runs the real scripts against a throwaway git repo under ``tmp_path`` (never the real
repo, never the real cache dir). A ``python3``/``python`` shim on PATH logs each ``-m pytest`` invocation,
which is how "this run was served from the cache" and "pytest was never started" are asserted.

What is pinned here (the hook change's guarantees):
  * a passing run is cached and reused by both hooks while the working tree is byte-identical;
  * ANY tree change (even an unrelated file) invalidates the cache, a failing run is never cached;
  * a genuine failure still blocks at Stop (and the 2-block cap still releases on the 3rd);
  * an interpreter without the project deps is a skip (stderr line, no block), never a failure;
    a repo ModuleNotFoundError / ``cannot import name`` / undeclared missing module still blocks;
  * the test mapping (exact, name family, capped importers, hub modules left alone).
"""

import json
import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
HOOKS = REPO / ".claude" / "hooks"
EDIT_HOOK = HOOKS / "verify_targeted_tests.sh"
STOP_HOOK = HOOKS / "verify_before_stop.sh"
LIB = HOOKS / "_verify_lib.sh"

pytestmark = pytest.mark.skipif(
    not all(shutil.which(t) for t in ("bash", "jq", "git")),
    reason="hooks need bash, jq and git",
)
needs_timeout = pytest.mark.skipif(
    not (shutil.which("timeout") or shutil.which("gtimeout")),
    reason="needs GNU timeout (or gtimeout)",
)

PASSING_TEST = "from foo import add\n\n\ndef test_add():\n    assert add(1, 2) == 3\n"
FAILING_TEST = "from foo import add\n\n\ndef test_add():\n    assert add(1, 2) == 4\n"


def _clean_env(extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "GIT_"))}
    env.update(extra or {})
    return env


def _run(cmd, cwd, env, stdin=None):
    return subprocess.run(
        cmd, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, check=False, timeout=180
    )


class World:
    """A throwaway repo + a python shim that logs every pytest invocation."""

    def __init__(self, tmp_path: Path):
        self.root = tmp_path
        self.repo = tmp_path / "repo"
        self.shim = tmp_path / "shim"
        self.log = tmp_path / "pytest_calls.log"
        self.cache = tmp_path / "cache"
        self.tmpdir = tmp_path / "tmp"
        for d in (self.repo / "tests", self.shim, self.tmpdir):
            d.mkdir(parents=True)
        self.log.write_text("")
        self.write_shims(real=True)
        self.env_extra = {}
        self.write("foo.py", "def add(a, b):\n    return a + b\n")
        self.write("tests/test_foo.py", PASSING_TEST)
        self.write("requirements.txt", "fakedep-pkg-xyz==1.0\npytest==9.1.0\n")
        # Like the real repo: bytecode is ignored, otherwise the first run's own __pycache__ would
        # change the tree fingerprint and every rerun would (correctly) miss the cache.
        self.write(".gitignore", "__pycache__/\n.venv/\n")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
        # The uncommitted change the Stop gate keys on.
        self.write("foo.py", "def add(a, b):\n    return a + b\n\n\n# edited\n")

    # -- plumbing ---------------------------------------------------------------------------------
    def write_shims(self, real: bool):
        flags = "" if real else "-I -S "  # bare: no site-packages => no pytest / pydantic_settings
        body = (
            "#!/bin/sh\n"
            f'case "$*" in *"-m pytest"*) echo "$*" >> "{self.log}";; esac\n'
            f'exec "{sys.executable}" {flags}"$@"\n'
        )
        for name in ("python3", "python"):
            p = self.shim / name
            p.write_text(body)
            p.chmod(0o755)

    def write(self, rel, text):
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def git(self, *args):
        return _run(["git", *args], self.repo, _clean_env())

    def env(self):
        extra = {
            "PATH": f"{self.shim}{os.pathsep}{os.environ['PATH']}",
            "STOCKPY_VERIFY_CACHE_DIR": str(self.cache),
            "TMPDIR": str(self.tmpdir),
        }
        extra.update(self.env_extra)
        return _clean_env(extra)

    def calls(self):
        return [ln for ln in self.log.read_text().splitlines() if ln.strip()]

    # -- the two hooks ----------------------------------------------------------------------------
    def edit(self, rel):
        payload = json.dumps({"tool_input": {"file_path": str(self.repo / rel)}})
        return _run(["bash", str(EDIT_HOOK)], self.repo, self.env(), payload)

    def stop(self, session="s1"):
        payload = json.dumps({"cwd": str(self.repo), "session_id": session})
        return _run(["bash", str(STOP_HOOK)], self.repo, self.env(), payload)

    def map(self, rel):
        script = f'. "{LIB}"; vl_map_tests "{rel}"; echo "EXACT=${{VL_EXACT[*]:-}}"; echo "EXTRA=${{VL_EXTRA[*]:-}}"'
        out = _run(["bash", "-c", script], self.repo, self.env()).stdout.splitlines()
        return out[0].removeprefix("EXACT=").split(), out[1].removeprefix("EXTRA=").split()


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


def _blocked(proc):
    return bool(proc.stdout.strip()) and json.loads(proc.stdout).get("decision") == "block"


# ---------------------------------------------------------------------------------------------------
# Edit-time hook
# ---------------------------------------------------------------------------------------------------
def test_edit_hook_pass_is_quiet_and_served_from_cache_next_time(world):
    first = world.edit("foo.py")
    assert first.returncode == 0 and first.stdout == "" and len(world.calls()) == 1
    second = world.edit("foo.py")
    assert second.returncode == 0 and second.stdout == ""
    assert len(world.calls()) == 1, "identical tree, already proven passing: pytest must not run again"


def test_edit_hook_uses_cheap_flags(world):
    world.edit("foo.py")
    (call,) = world.calls()
    for flag in ("-x", "-p no:cacheprovider", "--no-header", "--tb=short", "tests/test_foo.py"):
        assert flag in call
    assert "not network and not slow" in call


def test_edit_hook_failure_is_reported_and_never_cached(world):
    world.write("tests/test_foo.py", FAILING_TEST)
    first = world.edit("foo.py")
    assert first.returncode == 0  # PostToolUse can only inform
    ctx = json.loads(first.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "FAILED" in ctx and "tests/test_foo.py" in ctx and "assert 3 == 4" in ctx
    world.edit("foo.py")
    assert len(world.calls()) == 2, "a failure must be re-run, never served from the cache"


def test_tree_change_anywhere_invalidates_the_cache(world):
    world.edit("foo.py")
    world.write("docs_note.md", "an unrelated file\n")  # a test could read any file
    world.edit("foo.py")
    assert len(world.calls()) == 2


def test_edit_hook_ignores_tests_docs_and_files_outside_the_repo(world, tmp_path):
    outside = tmp_path / "elsewhere" / "foo.py"
    outside.parent.mkdir()
    outside.write_text("x = 1\n")
    for target in ("tests/test_foo.py", "docs/foo.py", ".claude/foo.py"):
        world.write(target, "x = 1\n")
        assert world.edit(target).returncode == 0
    payload = json.dumps({"tool_input": {"file_path": str(outside)}})
    assert _run(["bash", str(EDIT_HOOK)], world.repo, world.env(), payload).returncode == 0
    assert world.calls() == []


def test_edit_hook_big_mapped_set_runs_only_the_exact_file(world):
    for i in range(4):
        world.write(f"tests/test_foo_extra{i}.py", "def test_ok():\n    assert True\n")
    world.edit("foo.py")
    (call,) = world.calls()
    assert "tests/test_foo.py" in call and "test_foo_extra" not in call


def test_edit_hook_small_mapped_set_runs_all_of_it(world):
    world.write("tests/test_foo_extra.py", "def test_ok():\n    assert True\n")
    world.edit("foo.py")
    (call,) = world.calls()
    assert "tests/test_foo.py" in call and "tests/test_foo_extra.py" in call


@needs_timeout
def test_edit_hook_timeout_is_not_a_failure_and_defers_to_stop(world):
    world.write("tests/test_foo.py", "import time\n\n\ndef test_slow():\n    time.sleep(30)\n")
    world.env_extra["STOCKPY_EDIT_TEST_TIMEOUT"] = "1"
    first = world.edit("foo.py")
    ctx = json.loads(first.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "NOT a failure" in ctx and "Stop gate" in ctx and "FAILED" not in ctx
    world.edit("foo.py")
    assert len(world.calls()) == 1, "a file that just timed out is skipped at edit time (left to Stop)"


# ---------------------------------------------------------------------------------------------------
# Stop gate: enforcement is unchanged
# ---------------------------------------------------------------------------------------------------
def test_stop_passes_when_tests_pass_and_reuses_the_edit_time_pass(world):
    world.edit("foo.py")
    assert len(world.calls()) == 1
    stop = world.stop()
    assert stop.returncode == 0 and stop.stdout == ""
    assert len(world.calls()) == 1, "Stop must reuse the pass the edit hook proved for this exact tree"
    world.stop()
    assert len(world.calls()) == 1


def test_stop_reruns_after_the_tree_changed_since_the_cached_pass(world):
    world.edit("foo.py")
    world.write("other.py", "y = 2\n")  # edit hook never ran for this, and test_foo could import it
    world.stop()
    assert len(world.calls()) == 2


def test_stop_blocks_a_real_failure_twice_then_releases(world):
    world.write("tests/test_foo.py", FAILING_TEST)
    for _ in range(2):
        proc = world.stop()
        assert _blocked(proc)
        reason = json.loads(proc.stdout)["reason"]
        assert "tests/test_foo.py" in reason and "assert 3 == 4" in reason
    third = world.stop()
    assert not _blocked(third) and "released after 2 failed attempts" in json.loads(third.stdout)["systemMessage"]
    assert len(world.calls()) == 2, "the released 3rd attempt does not run tests (unchanged cap behaviour)"


def test_stop_failure_is_not_cached_and_fixing_it_unblocks(world):
    world.write("tests/test_foo.py", FAILING_TEST)
    assert _blocked(world.stop())
    world.write("tests/test_foo.py", PASSING_TEST)
    fixed = world.stop()
    assert fixed.returncode == 0 and fixed.stdout == ""


def test_stop_with_nothing_to_enforce_is_a_noop(world):
    world.git("checkout", "--", "foo.py")  # no uncommitted .py changes
    proc = world.stop()
    assert proc.returncode == 0 and proc.stdout == "" and world.calls() == []


def test_stop_tier_b_failure_blocks_but_exact_passes_are_cached(world):
    world.write("tests/test_foo_family.py", "def test_bad():\n    assert False, 'family failure'\n")
    proc = world.stop()
    assert _blocked(proc) and "tests/test_foo_family.py" in json.loads(proc.stdout)["reason"]
    # Tier A passed in its own invocation and was recorded; only the failing family file re-runs.
    world.stop(session="s2")
    assert "tests/test_foo.py" not in world.calls()[-1]


@needs_timeout
def test_stop_tier_a_timeout_blocks_but_tier_b_timeout_does_not(world):
    sleeper = "import time\n\n\ndef test_slow():\n    time.sleep(30)\n"
    world.env_extra["STOCKPY_STOP_TEST_BUDGET"] = "2"
    world.write("tests/test_foo.py", sleeper)
    proc = world.stop()
    assert _blocked(proc) and "TIMED OUT" in json.loads(proc.stdout)["reason"]

    world.write("tests/test_foo.py", PASSING_TEST)
    world.write("tests/test_foo_slow.py", sleeper)
    world.env_extra["STOCKPY_STOP_TEST_BUDGET"] = "5"
    proc = world.stop(session="s2")
    assert not _blocked(proc)
    assert "not a failure, not blocking" in json.loads(proc.stdout)["systemMessage"]


# ---------------------------------------------------------------------------------------------------
# Wrong interpreter is a skip, never a test failure
# ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("hook", ["stop", "edit"])
def test_interpreter_without_project_deps_is_skipped_not_blocked(world, hook):
    world.write_shims(real=False)  # every python on PATH is bare: no pytest, no pydantic_settings
    world.write("tests/test_foo.py", FAILING_TEST)  # would block under a working interpreter
    proc = world.stop() if hook == "stop" else world.edit("foo.py")
    assert proc.returncode == 0 and proc.stdout == ""
    assert "hook skipped: interpreter has no project deps" in proc.stderr
    assert world.calls() == [], "pytest must never be started under an interpreter without deps"


def test_declared_dependency_missing_from_interpreter_is_skipped_not_blocked(world):
    world.write("tests/test_foo.py", "import fakedep_pkg_xyz\n\n\ndef test_x():\n    pass\n")
    proc = world.stop()
    assert proc.returncode == 0 and proc.stdout == ""
    assert "hook skipped: interpreter has no project deps" in proc.stderr
    assert "fakedep_pkg_xyz" in proc.stderr


@pytest.mark.parametrize(
    "body",
    [
        pytest.param("import foo.sub\n\n\ndef test_x():\n    pass\n", id="repo-module-missing"),
        pytest.param("from foo import nothing\n\n\ndef test_x():\n    pass\n", id="cannot-import-name"),
        pytest.param("import renamed_away_mod\n\n\ndef test_x():\n    pass\n", id="undeclared-missing-module"),
        pytest.param("from foo import add\n\n\ndef test_x():\n    assert add(1, 1) == 3\n", id="assertion"),
    ],
)
def test_genuine_breakage_still_blocks(world, body):
    world.write("tests/test_foo.py", body)
    proc = world.stop()
    assert _blocked(proc), proc.stderr


def test_assertion_failure_plus_declared_missing_dep_still_blocks(world):
    world.write("tests/test_foo.py", FAILING_TEST)
    world.write("tests/test_foo_deps.py", "import fakedep_pkg_xyz\n")
    assert _blocked(world.stop())


def test_broken_venv_falls_through_to_a_working_interpreter(world):
    venv_py = world.repo / ".venv" / "bin" / "python3"
    venv_py.parent.mkdir(parents=True)
    venv_py.write_text("#!/bin/sh\nexit 1\n")
    venv_py.chmod(0o755)
    world.write_shims(real=True)
    proc = world.stop()
    assert proc.returncode == 0 and proc.stdout == "" and len(world.calls()) == 1


def test_explicit_python_override_is_used_first(world, tmp_path):
    marker = tmp_path / "override_used"
    override = tmp_path / "my_python"
    override.write_text(f'#!/bin/sh\ntouch "{marker}"\nexec "{sys.executable}" "$@"\n')
    override.chmod(0o755)
    world.env_extra["STOCKPY_HOOK_PYTHON"] = str(override)
    world.stop()
    assert marker.exists()


# ---------------------------------------------------------------------------------------------------
# Mapping
# ---------------------------------------------------------------------------------------------------
def test_map_exact_family_and_missing(world):
    world.write("tests/test_foo_b.py", "")
    world.write("tests/test_foo_a.py", "")
    exact, extra = world.map("foo.py")
    assert exact == ["tests/test_foo.py"]
    assert extra == ["tests/test_foo_a.py", "tests/test_foo_b.py"]
    assert world.map("nothing.py") == ([], [])


def test_map_importers_are_included_when_few_and_dropped_for_hub_modules(world):
    world.write("pkg/__init__.py", "")
    world.write("pkg/mod.py", "X = 1\n")
    world.write("tests/test_a.py", "from pkg.mod import X\n")
    world.write("tests/test_b.py", "import pkg.mod as m\n")
    world.write("tests/test_c.py", "from pkg import mod\n")
    world.write("tests/test_d.py", "from pkg import other, mod\n")
    world.write("tests/test_e.py", "from pkg import other\n")  # imports a sibling, not mod
    exact, extra = world.map("pkg/mod.py")
    assert exact == []
    assert extra == ["tests/test_a.py", "tests/test_b.py", "tests/test_c.py", "tests/test_d.py"]

    for i in range(7):  # 11 importers > 6: a hub, an arbitrary subset would be noise
        world.write(f"tests/test_hub{i}.py", "from pkg.mod import X\n")
    assert world.map("pkg/mod.py") == ([], [])


def test_map_package_init_uses_the_package_name(world):
    world.write("pkg/__init__.py", "")
    world.write("tests/test_pkg.py", "")
    exact, _ = world.map("pkg/__init__.py")
    assert exact == ["tests/test_pkg.py"]


def test_map_extra_is_capped(world):
    for i in range(10):
        world.write(f"tests/test_foo_{i:02d}.py", "")
    _, extra = world.map("foo.py")
    assert len(extra) == 6 and extra == sorted(extra)


def test_hook_scripts_have_no_bash4_only_constructs():
    """macOS ships bash 3.2: no mapfile/readarray, no associative arrays, no ${var,,}/${var^^}."""
    for script in (EDIT_HOOK, STOP_HOOK, LIB):
        text = textwrap.dedent(script.read_text())
        code = "\n".join(ln for ln in text.splitlines() if not ln.lstrip().startswith("#"))
        for banned in ("mapfile", "readarray", "declare -A", ",,}", "^^}"):
            assert banned not in code, f"{script.name} uses bash-4 construct {banned!r}"
        assert subprocess.run(["bash", "-n", str(script)], capture_output=True, check=False, timeout=30).returncode == 0
