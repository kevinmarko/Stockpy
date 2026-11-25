"""Behavioural tests for the Claude Code verification hooks:

* ``.claude/hooks/verify_targeted_tests.sh`` (PostToolUse, non-blocking, runs after every edit)
* ``.claude/hooks/verify_before_stop.sh``    (Stop, the blocking gate, max 2 blocks per session)
* ``.claude/hooks/_verify_lib.sh``           (mapping, pass cache, interpreter resolution)

Every scenario runs the real scripts against a throwaway git repo under ``tmp_path`` (never the real
repo, never the real cache dir). A ``python3``/``python`` shim on PATH logs each ``-m pytest`` invocation,
which is how "this run was served from the cache" and "pytest was never started" are asserted.

What is pinned here (the hook change's guarantees):
  * a passing run is cached and reused by both hooks while the working tree is byte-identical;
  * ANY tree change (even an unrelated file) invalidates the cache, a failing run is never cached, and an
    untracked entry whose content cannot be hashed disables the cache instead of truncating the digest;
  * a genuine failure still blocks at Stop (and the 2-block cap still releases on the 3rd);
  * an interpreter without the project deps is a skip (stderr line, no block), never a failure;
    a repo ModuleNotFoundError / ``cannot import name`` / undeclared missing module still blocks, and so
    does a missing OPTIONAL package (requirements-optional.txt is not "declared");
  * import names that differ from their distribution (yaml -> PyYAML, ...) still count as declared;
  * the test mapping (exact, name family, capped importers, hub modules left alone), a changed
    ``.claude/hooks/*.sh`` maps to the hook tests (blocking tier A), a changed ``tests/test_*.py`` maps to
    itself as a capped (``STOCKPY_STOP_SELF_TEST_MAX``) tier B class: a failure blocks, a timeout is a
    message, files over the cap are reported as NOT run;
  * tiers run in chunks and record each passing chunk, so a timeout keeps the progress made, and an
    env-only failure in one chunk never hides a real failure in a later one;
  * the Stop gate's time budget starts at the top of the script and interpreter probing is bounded.

Speed (this file is in the offline suite): one throwaway repo per module is ``reset()`` between tests
instead of rebuilt (its interpreter-probe cache survives so the ~0.25 s ``import pydantic_settings`` probe
is paid once), the inner pytest runs with plugin autoload off, scenarios that only classify text call the
library functions directly, the timeout scenarios use 1-3 s budgets, and scenarios that only need "pytest ran
and passed" (gating, caching, budget arithmetic) let the shim answer ``-m pytest`` itself (``fake_pytest``);
everything that depends on what pytest actually reports still runs the real one.
"""

import json
import os
import shutil
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from types import SimpleNamespace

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
PLAIN_PASS = "def test_ok():\n    assert True\n"
PLAIN_FAIL = "def test_bad():\n    assert False, 'plain failure'\n"
SLEEPER = "import time\n\n\ndef test_slow():\n    time.sleep(10)\n"
HOOK_TEST = "tests/test_hook_verify_cache.py"  # what a changed .claude/hooks/*.sh maps to


def _mnfe(name: str) -> str:
    """A test module that fails to import exactly like a missing package does (independent of what the
    interpreter running the suite happens to have installed)."""
    return f"raise ModuleNotFoundError(\"No module named '{name}'\")\n"


# Hook tunables an operator may have exported: they would silently change what the scenarios below measure.
_HOOK_TUNABLES = ("STOCKPY_HOOK_", "STOCKPY_VERIFY_", "STOCKPY_STOP_", "STOCKPY_EDIT_")
# Interpreter-probe limits for scenarios that are not about probing (see World.env). They are under the
# 180 s subprocess timeout of _run, so a real hang still fails the test instead of stalling it.
_TEST_PROBE_TIMEOUT = "60"
_TEST_PROBE_BUDGET = "90"


def _clean_env(extra=None):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("PYTEST_", "GIT_", *_HOOK_TUNABLES))}
    # Speed / determinism, not behaviour: the throwaway repo's tests are plain pytest, so autoloading every
    # installed plugin (xdist, cov, hypothesis, ...) only doubles each hook run's start-up; and without
    # bytecode, an equal-sized rewrite of a test file within one second cannot run a stale .pyc.
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env.update(extra or {})
    return env


def _run(cmd, cwd, env, stdin=None, timeout=180):
    return subprocess.run(
        cmd, cwd=cwd, env=env, input=stdin, capture_output=True, text=True, check=False, timeout=timeout
    )


class World:
    """A throwaway repo + a python shim that logs every pytest invocation. Built once per module and
    ``reset()`` to its base state before each test."""

    def __init__(self, root: Path):
        self.root = root
        self.repo = root / "repo"
        self.shim = root / "shim"
        self.log = root / "pytest_calls.log"
        self.probe_log = root / "probe_calls.log"
        self.timeout_log = root / "timeout_calls.log"
        self.cache = root / "cache"
        self.tmpdir = root / "tmp"
        self.env_extra = {}
        self._shim_key = None
        self._timeout_logged = False
        for d in (self.repo / "tests", self.shim, self.tmpdir, self.cache):
            d.mkdir(parents=True)
        self.write("foo.py", "def add(a, b):\n    return a + b\n")
        self.write("tests/test_foo.py", PASSING_TEST)
        self.write(HOOK_TEST, PLAIN_PASS)
        self.write("requirements.txt", "fakedep-pkg-xyz==1.0\npytest==9.1.0\n")
        self.write("requirements-optional.txt", "tensorflow>=2.19\nfaiss-cpu>=1.8.0\n")
        # Like the real repo: bytecode is ignored, otherwise the first run's own __pycache__ would
        # change the tree fingerprint and every rerun would (correctly) miss the cache.
        self.write(".gitignore", "__pycache__/\n.venv/\n")
        self.git("init", "-q")
        self.git("add", "-A")
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "base")
        self.base = self.git("rev-parse", "HEAD").stdout.strip()
        self.reset()

    # -- plumbing ---------------------------------------------------------------------------------
    def reset(self):
        """Back to: base commit + the one uncommitted edit of foo.py the Stop gate keys on, an empty pass/
        slow cache (the probe cache is kept: it only depends on the shims), real shims, no env overrides."""
        self.git("reset", "-q", "--hard", self.base)
        self.git("clean", "-ffdxq")
        for child in self.cache.iterdir():
            if child.name != "probe":
                shutil.rmtree(child) if child.is_dir() else child.unlink()
        for child in self.tmpdir.iterdir():
            shutil.rmtree(child) if child.is_dir() else child.unlink()
        for log in (self.log, self.probe_log, self.timeout_log):
            log.write_text("")
        self.env_extra = {}
        self.set_shims()  # real python, no timeout log (a no-op unless the previous test changed them)
        self.write("foo.py", "def add(a, b):\n    return a + b\n\n\n# edited\n")

    def shim_body(self, bare=False, probe_sleep=0, probe_hang=False):
        flags = "-I -S " if bare else ""  # bare: no site-packages => no pytest / pydantic_settings
        probe = f'echo "$0" >> "{self.probe_log}"; '
        if probe_hang:
            probe += "exec sleep 10"
        elif probe_sleep:
            probe += f"sleep {probe_sleep}"
        else:
            probe += ":"
        return (
            "#!/bin/sh\n"
            f'case "$*" in *"import pytest"*) {probe};; esac\n'
            # HOOKTEST_FAKE_PYTEST (see fake_pytest): log the invocation, report success, run nothing; a call
            # naming a file that contains HOOKTEST_FAKE_HANG_ON hangs instead (for `timeout` to kill).
            f'case "$*" in *"-m pytest"*) echo "$*" >> "{self.log}"\n'
            '  if [ -n "${HOOKTEST_FAKE_PYTEST:-}" ]; then\n'
            '    case "$*" in *"${HOOKTEST_FAKE_HANG_ON:-@@never@@}"*) exec sleep 10;; esac\n'
            "    exit 0\n"
            "  fi;; esac\n"
            f'exec "{sys.executable}" {flags}"$@"\n'
        )

    def set_shims(self, bare=False, probe_sleep=0, probe_hang=False, log_timeouts=False):
        key = (bare, probe_sleep, probe_hang)
        if key != self._shim_key:  # what a probe answers changed: forget the cached probe results
            self._shim_key = key
            body = self.shim_body(bare, probe_sleep, probe_hang)
            for name in ("python3", "python"):
                self.install_exe(self.shim / name, body)
            self.clear_probe_cache()
        timeout_shim = self.shim / "timeout"
        if log_timeouts != self._timeout_logged:
            self._timeout_logged = log_timeouts
            timeout_shim.unlink(missing_ok=True)
            if log_timeouts:
                real = shutil.which("timeout") or shutil.which("gtimeout")
                self.install_exe(timeout_shim, f'#!/bin/sh\necho "$*" >> "{self.timeout_log}"\nexec "{real}" "$@"\n')

    def fake_pytest(self):
        """The shim answers `-m pytest` with success instead of starting pytest (it still logs the call)."""
        self.env_extra["HOOKTEST_FAKE_PYTEST"] = "1"

    def install_exe(self, path: Path, body: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(body)
        path.chmod(0o755)

    def clear_probe_cache(self):
        shutil.rmtree(self.cache / "probe", ignore_errors=True)

    def write(self, rel, text):
        p = self.repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)

    def git(self, *args):
        return _run(["git", *args], self.repo, _clean_env())

    def commit_files(self, files: dict):
        """Commit just these files (the uncommitted foo.py edit stays uncommitted): tests that already
        exist at the Stop gate, i.e. are NOT themselves part of the change."""
        for rel, text in files.items():
            self.write(rel, text)
        self.git("add", "--", *files)
        self.git("-c", "user.name=t", "-c", "user.email=t@t", "commit", "-q", "-m", "more", "--", *files)

    def env(self):
        extra = {
            "PATH": f"{self.shim}{os.pathsep}{os.environ['PATH']}",
            "STOCKPY_VERIFY_CACHE_DIR": str(self.cache),
            "TMPDIR": str(self.tmpdir),
            # Generous interpreter-probe limits (production defaults: 10 s each, 15 s total). The probe imports
            # pytest + pydantic_settings with the real interpreter, and under a full `-n auto` suite on a
            # small machine that cold import can exceed 10 s: the probe then times out, the hook reports
            # "hook skipped", runs no tests, and caches the interpreter as bad for 120 s (so later tests in
            # this module skip too). Tests that exercise probe bounding set their own values via env_extra,
            # which is applied after this and wins.
            "STOCKPY_VERIFY_PROBE_TIMEOUT": _TEST_PROBE_TIMEOUT,
            "STOCKPY_VERIFY_PROBE_BUDGET": _TEST_PROBE_BUDGET,
        }
        extra.update(self.env_extra)
        return _clean_env(extra)

    def calls(self):
        return [ln for ln in self.log.read_text().splitlines() if ln.strip()]

    def probes(self):
        return [ln for ln in self.probe_log.read_text().splitlines() if ln.strip()]

    def pytest_timeouts(self):
        """The `timeout` seconds each pytest run was given (needs set_shims(log_timeouts=True))."""
        lines = [ln.split() for ln in self.timeout_log.read_text().splitlines() if "-m pytest" in ln]
        return [int(tokens[2]) for tokens in lines]  # "-k 5 <secs> <python> -m pytest ..."

    # -- the two hooks ----------------------------------------------------------------------------
    def edit(self, rel):
        payload = json.dumps({"tool_input": {"file_path": str(self.repo / rel)}})
        return _run(["bash", str(EDIT_HOOK)], self.repo, self.env(), payload)

    def stop(self, session="s1", timeout=180):
        payload = json.dumps({"cwd": str(self.repo), "session_id": session})
        return _run(["bash", str(STOP_HOOK)], self.repo, self.env(), payload, timeout=timeout)

    # -- the library, called directly (a bash process, no pytest) ----------------------------------
    def lib(self, script):
        return _run(["bash", "-c", f'. "{LIB}"; {script}'], self.repo, self.env())

    def map(self, rel):
        script = f'vl_map_tests "{rel}"; echo "EXACT=${{VL_EXACT[*]:-}}"; echo "EXTRA=${{VL_EXTRA[*]:-}}"'
        out = self.lib(script).stdout.splitlines()
        return out[0].removeprefix("EXACT=").split(), out[1].removeprefix("EXTRA=").split()

    def map_changed(self, *rels):
        """{path: (exact, extra, self)} from vl_map_changed, one bash process for all paths."""
        script = "for p in " + " ".join(f'"{r}"' for r in rels) + "; do vl_map_changed \"$p\"; "
        script += 'echo "$p|${VL_EXACT[*]:-}|${VL_EXTRA[*]:-}|${VL_SELF[*]:-}"; done'
        result = {}
        for line in self.lib(script).stdout.splitlines():
            path, exact, extra, own = line.split("|")
            result[path] = (exact.split(), extra.split(), own.split())
        return result

    def declared(self, *modules):
        """{module: bool} from vl_is_declared_dep against the repo's requirements.txt."""
        script = "for m in " + " ".join(f'"{m}"' for m in modules)
        script += '; do if vl_is_declared_dep "$m"; then echo "$m|1"; else echo "$m|0"; fi; done'
        return {m: flag == "1" for m, flag in (ln.split("|") for ln in self.lib(script).stdout.splitlines())}

    def fingerprint(self):
        """VL_FP for the current tree ("" = caching disabled)."""
        return self.lib('vl_cache_init; python_bin=fakepy; vl_tree_fingerprint; printf "%s" "$VL_FP"').stdout


@pytest.fixture(scope="module")
def _shared_world(tmp_path_factory):
    return World(tmp_path_factory.mktemp("hookworld"))


@pytest.fixture
def world(_shared_world):
    _shared_world.reset()
    return _shared_world


@pytest.fixture(scope="module")
def first_pass_edit(_shared_world):
    """One passing edit-hook run and an immediate identical rerun, shared by the two tests that only
    look at different parts of it."""
    w = _shared_world
    w.reset()
    first = w.edit("foo.py")
    calls_after_first = w.calls()
    second = w.edit("foo.py")
    return SimpleNamespace(first=first, second=second, calls_first=calls_after_first, calls_all=w.calls())


def _blocked(proc):
    return bool(proc.stdout.strip()) and json.loads(proc.stdout).get("decision") == "block"


# ---------------------------------------------------------------------------------------------------
# Edit-time hook
# ---------------------------------------------------------------------------------------------------
def test_edit_hook_pass_is_quiet_and_served_from_cache_next_time(first_pass_edit):
    r = first_pass_edit
    assert r.first.returncode == 0 and r.first.stdout == "" and len(r.calls_first) == 1
    assert r.second.returncode == 0 and r.second.stdout == ""
    assert len(r.calls_all) == 1, "identical tree, already proven passing: pytest must not run again"


def test_edit_hook_uses_cheap_flags(first_pass_edit):
    (call,) = first_pass_edit.calls_first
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
    world.fake_pytest()
    world.edit("foo.py")
    world.write("docs_note.md", "an unrelated file\n")  # a test could read any file
    world.edit("foo.py")
    assert len(world.calls()) == 2


def test_edit_hook_ignores_unmapped_paths_and_files_outside_the_repo(world, tmp_path):
    outside = tmp_path / "elsewhere" / "foo.py"
    outside.parent.mkdir()
    outside.write_text("x = 1\n")
    unmapped = (
        "docs/foo.py",
        ".claude/foo.py",
        ".agents/foo.py",
        "tests/conftest.py",
        "tests/helpers.py",
        "tests/sub/test_deep.py",
        ".claude/other.sh",
        "scripts/run.sh",
    )
    for target in unmapped:
        world.write(target, "x = 1\n")
        assert world.edit(target).returncode == 0
    payload = json.dumps({"tool_input": {"file_path": str(outside)}})
    assert _run(["bash", str(EDIT_HOOK)], world.repo, world.env(), payload).returncode == 0
    assert world.calls() == []


def test_edit_hook_big_mapped_set_runs_only_the_exact_file(world):
    world.fake_pytest()
    for i in range(4):
        world.write(f"tests/test_foo_extra{i}.py", PLAIN_PASS)
    world.edit("foo.py")
    (call,) = world.calls()
    assert "tests/test_foo.py" in call and "test_foo_extra" not in call


def test_edit_hook_small_mapped_set_runs_all_of_it(world):
    world.fake_pytest()
    world.write("tests/test_foo_extra.py", PLAIN_PASS)
    world.edit("foo.py")
    (call,) = world.calls()
    assert "tests/test_foo.py" in call and "tests/test_foo_extra.py" in call


@needs_timeout
def test_edit_hook_timeout_is_not_a_failure_and_defers_to_stop(world):
    world.write("tests/test_foo.py", SLEEPER)
    world.env_extra["STOCKPY_EDIT_TEST_TIMEOUT"] = "0.5"  # GNU timeout takes fractions; killed either way
    first = world.edit("foo.py")
    ctx = json.loads(first.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "NOT a failure" in ctx and "Stop gate" in ctx and "FAILED" not in ctx
    world.edit("foo.py")
    assert len(world.calls()) == 1, "a file that just timed out is skipped at edit time (left to Stop)"


# ---------------------------------------------------------------------------------------------------
# A changed test maps to itself; a changed hook script maps to the hook tests (both hooks)
# ---------------------------------------------------------------------------------------------------
def test_edit_hook_edited_test_file_runs_itself(world):
    world.commit_files({"tests/test_standalone.py": PLAIN_PASS})
    world.write("tests/test_standalone.py", PLAIN_FAIL)
    proc = world.edit("tests/test_standalone.py")
    ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "FAILED" in ctx and "tests/test_standalone.py" in ctx and "plain failure" in ctx
    (call,) = world.calls()
    assert "tests/test_standalone.py" in call and "tests/test_foo.py" not in call


def test_edit_hook_edited_hook_script_runs_the_hook_tests(world):
    world.write(HOOK_TEST, PLAIN_FAIL)
    world.write(".claude/hooks/some_hook.sh", "#!/bin/sh\nexit 0\n")
    proc = world.edit(".claude/hooks/some_hook.sh")
    ctx = json.loads(proc.stdout)["hookSpecificOutput"]["additionalContext"]
    assert "FAILED" in ctx and HOOK_TEST in ctx
    (call,) = world.calls()
    assert HOOK_TEST in call


def test_map_changed_table(world):
    """The one mapping policy both hooks use, path by path."""
    for rel in ("tests/helpers.py", "tests/sub/test_deep.py", "tests/test_pkg/test_deep.py"):
        world.write(rel, "")  # they exist: only the policy keeps them out
    got = world.map_changed(
        "tests/test_foo.py",  # itself
        "tests/test_gone.py",  # a test that no longer exists has nothing to run
        "tests/conftest.py",
        "tests/helpers.py",
        "tests/sub/test_deep.py",  # nested test dirs are not mapped
        "tests/test_pkg/test_deep.py",  # ... even when the directory name looks like a test file
        ".claude/hooks/_verify_lib.sh",
        ".claude/hooks/verify_before_stop.sh",
        ".claude/hooks/sub/x.sh",
        ".claude/other.sh",
        ".claude/foo.py",
        "docs/foo.py",
        ".agents/foo.py",
        ".venv/x.py",
        "node_modules/x.py",
        "scripts/run.sh",
        "README.md",
        "foo.py",  # an ordinary module still maps to its test
        "nothing.py",
    )
    # a changed test is its own class (capped, tier B at the Stop gate), not an "exact" file; a hook script
    # and an ordinary module still map to blocking exact tests
    assert got["tests/test_foo.py"] == ([], [], ["tests/test_foo.py"])
    assert got[".claude/hooks/_verify_lib.sh"] == ([HOOK_TEST], [], [])
    assert got[".claude/hooks/verify_before_stop.sh"] == ([HOOK_TEST], [], [])
    assert got["foo.py"] == (["tests/test_foo.py"], [], [])
    nothing = ([], [], [])
    for path in (
        "tests/test_gone.py",
        "tests/conftest.py",
        "tests/helpers.py",
        "tests/sub/test_deep.py",
        "tests/test_pkg/test_deep.py",
        ".claude/hooks/sub/x.sh",
        ".claude/other.sh",
        ".claude/foo.py",
        "docs/foo.py",
        ".agents/foo.py",
        ".venv/x.py",
        "node_modules/x.py",
        "scripts/run.sh",
        "README.md",
        "nothing.py",
    ):
        assert got[path] == nothing, path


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
    world.fake_pytest()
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
    # The family file already exists (committed): it is related to the changed module, not itself changed.
    world.commit_files({"tests/test_foo_family.py": "def test_bad():\n    assert False, 'family failure'\n"})
    proc = world.stop()
    assert _blocked(proc) and "tests/test_foo_family.py" in json.loads(proc.stdout)["reason"]
    # Tier A passed in its own invocation and was recorded; only the failing family file re-runs.
    world.stop(session="s2")
    assert "tests/test_foo.py" not in world.calls()[-1]


@needs_timeout
def test_stop_tier_a_timeout_blocks_but_tier_b_timeout_does_not(world):
    world.env_extra.update(STOCKPY_STOP_TIER_A_MIN="1", STOCKPY_STOP_TIER_B_MIN="1")
    world.write("tests/test_foo.py", SLEEPER)
    world.env_extra["STOCKPY_STOP_TEST_BUDGET"] = "1"
    proc = world.stop()
    assert _blocked(proc) and "TIMED OUT" in json.loads(proc.stdout)["reason"]

    # Tier A passes (instantly: the shim fakes it), the related slow file hangs until `timeout` kills it.
    world.write("tests/test_foo.py", PASSING_TEST)
    world.commit_files({"tests/test_foo_slow.py": SLEEPER})
    world.fake_pytest()
    world.env_extra.update(HOOKTEST_FAKE_HANG_ON="test_foo_slow", STOCKPY_STOP_TEST_BUDGET="2")
    proc = world.stop(session="s2")
    assert not _blocked(proc)
    assert "not a failure, not blocking" in json.loads(proc.stdout)["systemMessage"]


# ---------------------------------------------------------------------------------------------------
# A changed tests/test_*.py maps to itself; a changed .claude/hooks/*.sh maps to the hook tests
# ---------------------------------------------------------------------------------------------------
def test_stop_changed_test_file_runs_itself_and_blocks_on_failure(world):
    world.git("checkout", "--", "foo.py")  # no source change: the test file is the only change
    world.commit_files({"tests/test_standalone.py": PLAIN_PASS})
    world.write("tests/test_standalone.py", PLAIN_FAIL)
    proc = world.stop()
    assert _blocked(proc), proc.stderr
    assert "tests/test_standalone.py" in json.loads(proc.stdout)["reason"]
    (call,) = world.calls()
    assert "tests/test_standalone.py" in call and "tests/test_foo.py" not in call


def test_stop_deleted_or_unmapped_changes_have_nothing_to_run(world):
    world.git("checkout", "--", "foo.py")
    # Failing tests that WOULD be mapped by name (tests/test_x.py for x.py, ...) if the exclusions leaked.
    world.commit_files({f"tests/test_{n}.py": PLAIN_FAIL for n in ("standalone", "x", "helpers", "conftest", "deep")})
    (world.repo / "tests" / "test_standalone.py").unlink()  # a deleted test has nothing to run
    for rel in ("tests/conftest.py", "tests/helpers.py", "tests/sub/deep.py", "docs/x.py", ".claude/x.py", ".agents/x.py"):
        world.write(rel, "# changed\n")
    world.write(".claude/other.sh", "#!/bin/sh\n")
    world.write("scripts/run.sh", "#!/bin/sh\n")
    proc = world.stop()
    assert proc.returncode == 0 and proc.stdout == "" and world.calls() == []


def test_stop_changed_hook_script_runs_the_hook_tests(world):
    world.git("checkout", "--", "foo.py")
    world.commit_files({".claude/hooks/some_hook.sh": "#!/bin/sh\nexit 0\n", HOOK_TEST: PLAIN_FAIL})
    world.write(".claude/hooks/some_hook.sh", "#!/bin/sh\nexit 1\n")  # the only change; the hook tests break
    proc = world.stop()
    assert _blocked(proc), proc.stderr
    assert HOOK_TEST in json.loads(proc.stdout)["reason"]
    (call,) = world.calls()
    assert HOOK_TEST in call


# ---------------------------------------------------------------------------------------------------
# Changed tests are a capped tier-B class; tiers run in chunks and keep the progress they made
# ---------------------------------------------------------------------------------------------------
def _changed_tests(world, names):
    """tests/test_<n>.py for each n: committed passing, then modified (so each is a changed test file),
    with no module change."""
    world.git("checkout", "--", "foo.py")
    world.commit_files({f"tests/test_{n}.py": PLAIN_PASS for n in names})
    for n in names:
        world.write(f"tests/test_{n}.py", PLAIN_PASS + f"\n# changed {n}\n")


def _tests_in(calls):
    """The tests/test_<x>.py arguments of these pytest invocations, in order."""
    return [tok for call in calls for tok in call.split() if tok.startswith("tests/test_") and tok.endswith(".py")]


@needs_timeout
def test_changed_test_of_a_changed_module_stays_blocking_tier_a(world):
    """foo.py AND tests/test_foo.py changed: the test is the module's exact-basename test, so it runs once,
    in tier A, where a timeout blocks."""
    world.write("tests/test_foo.py", SLEEPER)
    world.fake_pytest()
    world.env_extra.update(HOOKTEST_FAKE_HANG_ON="test_foo", STOCKPY_STOP_TEST_BUDGET="1", STOCKPY_STOP_TIER_A_MIN="1")
    proc = world.stop()
    assert _blocked(proc) and "TIMED OUT" in json.loads(proc.stdout)["reason"]
    assert len(world.calls()) == 1


def test_stop_caps_changed_test_files_per_run_and_reports_the_rest(world):
    world.fake_pytest()
    names = "abcdefgh"
    _changed_tests(world, names)
    first = world.stop()
    assert not _blocked(first)
    assert _tests_in(world.calls()) == [f"tests/test_{n}.py" for n in "abcdef"]  # default cap 6
    assert len(world.calls()) == 2, "6 files = 2 chunks of 3"
    message = json.loads(first.stdout)["systemMessage"]
    assert "NOT run" in message and "STOCKPY_STOP_SELF_TEST_MAX=6" in message
    assert "tests/test_g.py" in message and "tests/test_h.py" in message and "tests/test_a.py" not in message
    # The next Stop on the same tree: a..f are proven (cached), so they use no slot and g, h run.
    done = len(world.calls())
    second = world.stop(session="s2")
    assert _tests_in(world.calls()[done:]) == ["tests/test_g.py", "tests/test_h.py"]
    assert second.returncode == 0 and second.stdout == ""


@pytest.mark.parametrize("raw, ran", [("0", 1), ("2", 2)])  # a cap below 1 is raised to 1
def test_stop_self_test_cap_is_configurable_and_never_below_one(world, raw, ran):
    world.fake_pytest()
    _changed_tests(world, "abcd")
    world.env_extra["STOCKPY_STOP_SELF_TEST_MAX"] = raw
    proc = world.stop()
    assert _tests_in(world.calls()) == [f"tests/test_{n}.py" for n in "abcd"[:ran]]
    message = json.loads(proc.stdout)["systemMessage"]
    assert "NOT run" in message and all(f"tests/test_{n}.py" in message for n in "abcd"[ran:])


@needs_timeout
def test_stop_timed_out_tier_b_is_a_message_and_keeps_the_progress_of_the_chunks_that_passed(world):
    """The changed test files are tier B: a chunk that times out only informs (it does not block), and the
    chunks before it stay cached, so the retry starts at the chunk that did not finish."""
    world.fake_pytest()
    _changed_tests(world, "abcd")  # chunks: [a b c] [d]
    world.env_extra.update(HOOKTEST_FAKE_HANG_ON="test_d", STOCKPY_STOP_TEST_BUDGET="2", STOCKPY_STOP_TIER_B_MIN="1")
    first = world.stop()
    assert not _blocked(first)
    assert "not a failure, not blocking" in json.loads(first.stdout)["systemMessage"]
    assert _tests_in(world.calls()) == [f"tests/test_{n}.py" for n in "abcd"] and len(world.calls()) == 2
    del world.env_extra["HOOKTEST_FAKE_HANG_ON"]
    done = len(world.calls())
    second = world.stop(session="s2")
    assert _tests_in(world.calls()[done:]) == ["tests/test_d.py"], "the retry must not repeat a, b, c"
    assert second.returncode == 0 and second.stdout == ""


@needs_timeout
def test_stop_timed_out_tier_a_blocks_but_keeps_the_progress_of_the_chunks_that_passed(world):
    world.fake_pytest()
    world.git("checkout", "--", "foo.py")
    mods = "1234"
    world.commit_files({f"m{n}.py": "X = 1\n" for n in mods} | {f"tests/test_m{n}.py": PLAIN_PASS for n in mods})
    for n in mods:
        world.write(f"m{n}.py", "X = 2\n")  # four changed modules: tier A = [m1 m2 m3] [m4]
    world.env_extra.update(HOOKTEST_FAKE_HANG_ON="test_m4", STOCKPY_STOP_TEST_BUDGET="1", STOCKPY_STOP_TIER_A_MIN="1")
    first = world.stop()
    assert _blocked(first) and "TIMED OUT" in json.loads(first.stdout)["reason"]
    assert _tests_in(world.calls()) == [f"tests/test_m{n}.py" for n in mods] and len(world.calls()) == 2
    del world.env_extra["HOOKTEST_FAKE_HANG_ON"]
    done = len(world.calls())
    second = world.stop(session="s2")
    assert _tests_in(world.calls()[done:]) == ["tests/test_m4.py"], "the retry must not repeat m1..m3"
    assert second.returncode == 0 and second.stdout == ""


# ---------------------------------------------------------------------------------------------------
# Time budget: the deadline starts at the top of the script, probing is bounded
# ---------------------------------------------------------------------------------------------------
@needs_timeout
def test_stop_deadline_counts_the_time_spent_before_the_first_test_run(world):
    world.fake_pytest()
    world.set_shims(probe_sleep=1, log_timeouts=True)  # the interpreter probe alone costs >= 1 s
    world.env_extra["STOCKPY_STOP_TEST_BUDGET"] = "30"
    assert world.stop().returncode == 0
    (secs,) = world.pytest_timeouts()
    assert secs <= 29, f"tier A was given {secs}s of a 30s budget that had already spent >= 1s"


@needs_timeout
def test_stop_tier_a_floor_and_tier_b_starvation_with_no_budget_left(world):
    """Budget 0: tier A still gets its floor (5s by default; `timeout 0` would mean no limit at all) and
    tier B, which needs time left, is reported as not run instead of being started."""
    world.fake_pytest()
    world.set_shims(log_timeouts=True)
    world.commit_files({"tests/test_foo_family.py": PLAIN_FAIL})  # would block if it ran
    world.env_extra["STOCKPY_STOP_TEST_BUDGET"] = "0"
    proc = world.stop()
    assert not _blocked(proc)
    assert "no time budget was left" in json.loads(proc.stdout)["systemMessage"]
    assert world.pytest_timeouts() == [5]
    (call,) = world.calls()
    assert "test_foo_family" not in call


@needs_timeout
@pytest.mark.parametrize("floor, expected", [("3", 3), ("0", 1)])  # a zero floor is raised to 1s
def test_stop_tier_a_floor_is_configurable_and_never_zero(world, floor, expected):
    world.fake_pytest()
    world.set_shims(log_timeouts=True)
    world.env_extra.update(STOCKPY_STOP_TEST_BUDGET="0", STOCKPY_STOP_TIER_A_MIN=floor)
    assert world.stop().returncode == 0
    assert world.pytest_timeouts() == [expected]


def test_interpreter_candidates_are_probed_once(world):
    """The same executable reached by two spellings (an override, a relative .venv path, an activated venv on
    PATH, ...) is one candidate. The probe cache is keyed by the spelling, so it cannot dedupe these."""
    world.set_shims(bare=True)  # every probe fails, so every distinct candidate gets tried
    world.env_extra["STOCKPY_HOOK_PYTHON"] = f"{world.shim}/../shim/python3"  # == the shim `python3` on PATH
    proc = world.stop()
    assert proc.returncode == 0 and "hook skipped" in proc.stderr
    probed = [str(Path(p).resolve()) for p in world.probes()]
    assert sorted(probed) == [str(world.shim / "python"), str(world.shim / "python3")], world.probes()


@needs_timeout
def test_total_interpreter_probing_is_bounded(world):
    world.set_shims(probe_hang=True)
    body = world.shim_body(probe_hang=True)
    for name in ("python3", "python"):  # two more distinct candidates, all of which hang on import
        world.install_exe(world.repo / ".venv" / "bin" / name, body)
    world.clear_probe_cache()
    world.env_extra.update(STOCKPY_VERIFY_PROBE_TIMEOUT="1", STOCKPY_VERIFY_PROBE_BUDGET="2")
    started = time.monotonic()
    proc = world.stop(timeout=25)  # unbounded: 4 candidates x the 10 s default probe cap
    elapsed = time.monotonic() - started
    assert proc.returncode == 0 and proc.stdout == "" and "hook skipped" in proc.stderr
    assert len(world.probes()) <= 3, world.probes()
    assert elapsed < 12, f"probing took {elapsed:.1f}s with a 2s probe budget"


def test_world_env_gives_scenarios_generous_probe_limits_that_env_extra_overrides(world):
    """A cold probe slower than the 10 s production default (seen under a full `-n auto` suite on 4 cores)
    made the hook skip, so `world.calls()` came back empty in unrelated tests. Scenarios get generous probe
    limits by default; the probe-bounding tests above still set their own."""
    env = world.env()
    assert int(env["STOCKPY_VERIFY_PROBE_TIMEOUT"]) >= 60 and int(env["STOCKPY_VERIFY_PROBE_BUDGET"]) >= 90
    world.env_extra.update(STOCKPY_VERIFY_PROBE_TIMEOUT="1", STOCKPY_VERIFY_PROBE_BUDGET="2")
    env = world.env()
    assert (env["STOCKPY_VERIFY_PROBE_TIMEOUT"], env["STOCKPY_VERIFY_PROBE_BUDGET"]) == ("1", "2")


# ---------------------------------------------------------------------------------------------------
# Wrong interpreter is a skip, never a test failure
# ---------------------------------------------------------------------------------------------------
@pytest.mark.parametrize("hook", ["stop", "edit"])
def test_interpreter_without_project_deps_is_skipped_not_blocked(world, hook):
    world.set_shims(bare=True)  # every python on PATH is bare: no pytest, no pydantic_settings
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
    """Both files are changed tests, so they run in ONE pytest call (one chunk): the unimportable one must
    not abort the run before the assertion in the other one executes (--continue-on-collection-errors)."""
    world.git("checkout", "--", "foo.py")  # no module change: the two test files are the whole change
    world.write("tests/test_foo.py", FAILING_TEST)
    world.write("tests/test_foo_deps.py", "import fakedep_pkg_xyz\n")
    proc = world.stop()
    assert _blocked(proc) and "assert 3 == 4" in json.loads(proc.stdout)["reason"]
    assert len(world.calls()) == 1


def test_env_only_chunk_does_not_hide_a_real_failure_in_a_later_chunk(world):
    world.git("checkout", "--", "foo.py")
    world.write("tests/test_a_env.py", _mnfe("fakedep_pkg_xyz"))  # declared dep missing from the interpreter
    world.write("tests/test_b_real.py", PLAIN_FAIL)
    world.env_extra["STOCKPY_STOP_CHUNK"] = "1"  # two chunks: the env-only one first
    proc = world.stop()
    assert _blocked(proc), proc.stderr
    reason = json.loads(proc.stdout)["reason"]
    assert "tests/test_b_real.py" in reason and "plain failure" in reason
    assert len(world.calls()) == 2


def test_missing_optional_package_still_blocks(world):
    """requirements-optional.txt is not installed by default: a ModuleNotFoundError for one of its packages
    (a change adding an eager top-level `import tensorflow`) is a real failure, not a bare interpreter."""
    world.write("tests/test_foo.py", _mnfe("tensorflow"))
    proc = world.stop()
    assert _blocked(proc), proc.stderr
    assert "tensorflow" in json.loads(proc.stdout)["reason"]


def test_declared_dependency_classification(world):
    world.write(
        "requirements.txt",
        "PyYAML>=6.0.0\nscikit-learn==1.9.0\npython-dotenv==1.2.2\nbeautifulsoup4==4.15.0\n"
        "python-dateutil==2.9.0.post0  # comment\npillow==13.0.0\ngoogle-auth==2.55.0\ngoogle-genai>=0.3.0\n"
        "pyjwt>=2.15.0\npsycopg2-binary>=2.9.9\nmarkdown-it-py==4.2.0\npytest-xdist>=3.6\nnumpy>=2.0,<2.3\n"
        "pandas-ta>=0.3.14b\npandas-ta-classic==0.6.20\n",
    )
    world.write(
        "requirements-optional.txt",
        "# tensorflow is mentioned in a comment of requirements.txt too\ntensorflow>=2.19\nfaiss-cpu>=1.8.0\n"
        "sentence-transformers>=5.6.0\nplaywright>=1.40\n",
    )
    got = world.declared(
        "yaml", "sklearn.ensemble", "dotenv", "bs4", "dateutil.parser", "PIL", "google.genai", "google.auth.transport",
        "jwt", "psycopg2", "markdown_it", "xdist", "numpy", "pandas_ta", "pandas_ta_classic",
        "tensorflow", "faiss", "sentence_transformers", "playwright", "google", "google.cloud", "google.protobuf",
        "cv2", "pandas", "pandas_ta_other",
    )  # fmt: skip
    for m in (
        "yaml", "sklearn.ensemble", "dotenv", "bs4", "dateutil.parser", "PIL", "google.genai", "google.auth.transport",
        "jwt", "psycopg2", "markdown_it", "xdist", "numpy", "pandas_ta", "pandas_ta_classic",
    ):  # fmt: skip
        assert got[m], f"{m} should count as declared"
    for m in (
        "tensorflow", "faiss", "sentence_transformers", "playwright", "google", "google.cloud", "google.protobuf",
        "cv2", "pandas", "pandas_ta_other",
    ):  # fmt: skip
        assert not got[m], f"{m} must not count as declared"
    world.write("requirements.txt", "numpy>=2.0\n")  # an alias only counts when the distribution is listed
    assert world.declared("yaml", "numpy") == {"yaml": False, "numpy": True}


def test_import_name_differing_from_distribution_is_skipped_not_blocked(world):
    world.write("requirements.txt", "PyYAML>=6.0.0\npytest==9.1.0\n")
    world.write("tests/test_foo.py", _mnfe("yaml"))
    proc = world.stop()
    assert proc.returncode == 0 and proc.stdout == "", proc.stdout
    assert "hook skipped: interpreter has no project deps" in proc.stderr and "yaml" in proc.stderr


def test_broken_venv_falls_through_to_a_working_interpreter(world):
    world.fake_pytest()
    venv_py = world.repo / ".venv" / "bin" / "python3"
    world.install_exe(venv_py, "#!/bin/sh\nexit 1\n")
    world.clear_probe_cache()
    proc = world.stop()
    assert proc.returncode == 0 and proc.stdout == "" and len(world.calls()) == 1


def test_explicit_python_override_is_used_first(world):
    marker = world.root / "override_used"
    marker.unlink(missing_ok=True)
    override = world.root / "my_python"
    world.install_exe(override, f'#!/bin/sh\ntouch "{marker}"\nexit 0\n')  # "has the deps, tests pass"
    world.env_extra["STOCKPY_HOOK_PYTHON"] = str(override)
    world.stop()
    assert marker.exists()


# ---------------------------------------------------------------------------------------------------
# Pass-cache fingerprint
# ---------------------------------------------------------------------------------------------------
def test_fingerprint_changes_when_an_untracked_file_with_an_unusual_name_is_edited(world):
    """Quoting regression guard: git prints these paths C-quoted. (git's `hash-object --stdin-paths` happens
    to unquote them, so this passed before the NUL-safe rewrite too; the unhashable-entry tests below are
    the ones that did not.)"""
    names = ["café é.txt", 'we"ird.txt', "tab\there.txt", "-dash.txt"]
    for n in names:
        world.write(n, "one\n")
    before = world.fingerprint()
    assert before
    for n in names:
        world.write(n, "two\n")
        after = world.fingerprint()
        assert after and after != before, f"editing untracked {n!r} did not change the fingerprint"
        before = after


def test_fingerprint_sees_edits_after_a_dangling_symlink(world):
    """`hash-object --stdin-paths` dies at a path it cannot open and silently drops every path after it."""
    (world.repo / "a_dangling").symlink_to("nowhere")
    world.write("z.txt", "one\n")
    before = world.fingerprint()
    world.write("z.txt", "two\n")
    after = world.fingerprint()
    assert before and after and before != after
    (world.repo / "a_dangling").unlink()
    (world.repo / "a_dangling").symlink_to("somewhere_else")  # a retargeted link is a change too
    assert world.fingerprint() not in ("", after)


def test_unhashable_untracked_entry_disables_the_cache_instead_of_serving_a_stale_pass(world):
    world.fake_pytest()
    (world.repo / "nested").mkdir()
    _run(["git", "init", "-q"], world.repo / "nested", _clean_env())  # `ls-files -o` lists it as "nested/"
    world.write("nested/f.txt", "one\n")
    assert world.fingerprint() == ""
    world.edit("foo.py")
    world.write("nested/f.txt", "two\n")  # content the outer repo cannot see
    world.edit("foo.py")
    assert len(world.calls()) == 2, "no fingerprint, no cache: the second edit must run the tests again"


def test_cache_prune_only_touches_its_own_subdirectories(world):
    stale = time.time() - 3 * 86400
    precious = [world.cache / "precious.txt", world.cache / "other" / "deep.txt"]
    ours = [world.cache / sub / "old_entry" for sub in ("pass", "slow", "probe")]
    fresh = world.cache / "pass" / "fresh_entry"
    for p in [*precious, *ours, fresh]:
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("x\n")
    for p in [*precious, *ours]:
        os.utime(p, (stale, stale))
    assert world.lib("vl_cache_init").returncode == 0
    assert all(p.exists() for p in precious), "pruning must not reach outside pass/ slow/ probe/"
    assert not any(p.exists() for p in ours), "stale cache entries must still be pruned"
    assert fresh.exists()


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
