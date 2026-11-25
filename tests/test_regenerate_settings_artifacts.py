"""
tests/test_regenerate_settings_artifacts.py
===========================================
Pins scripts/regenerate_settings_artifacts.py against real git: a bare
"origin", the operator's own checkout (a feature branch with uncommitted work),
and a toy generator standing in for the census/liveness scripts.

The properties that make an unattended push to main safe:
- only the artifact files are ever committed (anything else aborts, exit 3);
- nothing is pushed when the self-check fails or on a dry run;
- the push is never forced: a lost race is retried from a fresh fetch, any other
  rejection stops (exit 4);
- the operator's checkout and its worktree list are left exactly as they were.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from scripts import regenerate_settings_artifacts as rsa

ARTIFACT = "docs/gen.json"

# Writes docs/gen.json from source.txt plus a volatile stamp line (like the real
# census's meta.git_commit, which changes on every commit); also writes extra.txt
# when EXTRA exists.
GEN_SCRIPT = """\
import pathlib, time
src = pathlib.Path("source.txt").read_text()
pathlib.Path("docs").mkdir(exist_ok=True)
pathlib.Path("docs/gen.json").write_text("generated:" + src + "\\nstamp:" + str(time.time_ns()))
if pathlib.Path("EXTRA").exists():
    pathlib.Path("extra.txt").write_text("not an artifact")
"""
# The toy freshness test: like the real ones, it ignores the volatile stamp.
VERIFY_SCRIPT = """\
import pathlib, sys
want = "generated:" + pathlib.Path("source.txt").read_text()
have = pathlib.Path("docs/gen.json").read_text().splitlines()[0]
sys.exit(0 if have == want else 1)
"""


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(["git", "-C", str(cwd), *args], capture_output=True, text=True,
                          timeout=60, check=True)
    return proc.stdout.strip()


@pytest.fixture
def repos(tmp_path, monkeypatch):
    for k, v in {"GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.invalid",
                 "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.invalid",
                 "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")}.items():
        monkeypatch.setenv(k, v)
    origin = tmp_path / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(origin)], check=True, timeout=60)

    seed = tmp_path / "seed"
    subprocess.run(["git", "clone", "-q", str(origin), str(seed)], check=True, timeout=60)
    _git(seed, "checkout", "-q", "-b", "main")
    (seed / "gen.py").write_text(GEN_SCRIPT)
    (seed / "verify.py").write_text(VERIFY_SCRIPT)
    (seed / "source.txt").write_text("v1")
    (seed / "docs").mkdir()
    (seed / ARTIFACT).write_text("generated:v1\nstamp:0")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "seed")
    _git(seed, "push", "-q", "origin", "main")

    operator = tmp_path / "operator"
    subprocess.run(["git", "clone", "-q", str(origin), str(operator)], check=True, timeout=60)
    _git(operator, "checkout", "-q", "-b", "my-feature")
    (operator / "wip.txt").write_text("uncommitted operator work")
    return origin, seed, operator


def _advance_source(seed: Path, value: str) -> None:
    """A main commit that changes what the artifact should say, without regenerating it."""
    _git(seed, "pull", "-q", "--ff-only", "origin", "main")
    (seed / "source.txt").write_text(value)
    _git(seed, "commit", "-q", "-am", f"source {value}")
    _git(seed, "push", "-q", "origin", "main")


def _run(operator: Path, **kw) -> rsa.Result:
    kw.setdefault("generators", [("gen.py",)])
    kw.setdefault("verify_cmd", (sys.executable, "verify.py"))
    return rsa.regenerate(operator, python=sys.executable, artifacts=(ARTIFACT,), **kw)


def _assert_operator_untouched(operator: Path) -> None:
    assert _git(operator, "rev-parse", "--abbrev-ref", "HEAD") == "my-feature"
    assert (operator / "wip.txt").read_text() == "uncommitted operator work"
    assert _git(operator, "status", "--porcelain") == "?? wip.txt"
    worktrees = [l for l in _git(operator, "worktree", "list", "--porcelain").splitlines()
                 if l.startswith("worktree ")]
    assert len(worktrees) == 1, worktrees


def test_already_fresh_pushes_nothing(repos):
    origin, _seed, operator = repos
    before = _git(origin, "rev-parse", "main")
    res = _run(operator, push=True)
    assert res.code == rsa.EXIT_OK and "already fresh" in res.message
    assert _git(origin, "rev-parse", "main") == before
    _assert_operator_untouched(operator)


def test_a_volatile_field_alone_never_commits(repos):
    """Regenerating always changes the stamp (the real census's git_commit), so a
    byte diff would push a pointless commit every night. Fresh is what the
    freshness check says, so nothing is pushed."""
    origin, _seed, operator = repos
    before = _git(origin, "rev-parse", "main")
    for _ in range(2):
        res = _run(operator, push=True)
        assert res.code == rsa.EXIT_OK and "already fresh" in res.message
    assert _git(origin, "rev-parse", "main") == before
    _assert_operator_untouched(operator)


def test_a_failing_check_that_regeneration_cannot_fix_is_an_error(repos):
    origin, _seed, operator = repos
    before = _git(origin, "rev-parse", "main")
    res = _run(operator, push=True, generators=[("-c", "pass")],
               verify_cmd=(sys.executable, "-c", "raise SystemExit(1)"))
    assert res.code == rsa.EXIT_FAILED and "changed nothing" in res.message
    assert _git(origin, "rev-parse", "main") == before
    _assert_operator_untouched(operator)


def test_stale_artifact_is_committed_alone_and_pushed(repos):
    origin, seed, operator = repos
    _advance_source(seed, "v2")
    base = _git(origin, "rev-parse", "main")

    res = _run(operator, push=True)

    assert res.code == rsa.EXIT_OK, res.message
    head = _git(origin, "rev-parse", "main")
    assert head == res.pushed_sha and _git(origin, "rev-parse", "main^") == base
    assert _git(origin, "show", "--format=%s", "-s", "main") == rsa.COMMIT_SUBJECT
    assert _git(origin, "show", "--name-only", "--format=", "main").splitlines() == [ARTIFACT]
    assert _git(origin, "show", f"main:{ARTIFACT}").splitlines()[0] == "generated:v2"
    _assert_operator_untouched(operator)


def test_dry_run_reports_but_pushes_nothing(repos):
    origin, seed, operator = repos
    _advance_source(seed, "v2")
    before = _git(origin, "rev-parse", "main")
    res = _run(operator, push=False)
    assert res.code == rsa.EXIT_OK and "dry run" in res.message and res.changed == [ARTIFACT]
    assert _git(origin, "rev-parse", "main") == before
    _assert_operator_untouched(operator)


def test_a_change_outside_the_artifacts_aborts_without_committing(repos):
    origin, seed, operator = repos
    _git(seed, "pull", "-q", "--ff-only", "origin", "main")
    (seed / "EXTRA").write_text("1")
    (seed / "source.txt").write_text("v2")
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", "make the generator write a non-artifact file")
    _git(seed, "push", "-q", "origin", "main")
    before = _git(origin, "rev-parse", "main")

    res = _run(operator, push=True)

    assert res.code == rsa.EXIT_UNEXPECTED_DIFF and "extra.txt" in res.message
    assert _git(origin, "rev-parse", "main") == before
    _assert_operator_untouched(operator)


def test_a_failed_self_check_pushes_nothing(repos):
    origin, seed, operator = repos
    _advance_source(seed, "v2")
    before = _git(origin, "rev-parse", "main")
    res = _run(operator, push=True, verify_cmd=(sys.executable, "-c", "raise SystemExit(1)"))
    assert res.code == rsa.EXIT_FAILED and "freshness check failed" in res.message
    assert _git(origin, "rev-parse", "main") == before
    _assert_operator_untouched(operator)


def test_a_failing_generator_pushes_nothing(repos):
    origin, seed, operator = repos
    _advance_source(seed, "v2")
    before = _git(origin, "rev-parse", "main")
    res = _run(operator, push=True, generators=[("-c", "raise SystemExit(2)")])
    assert res.code == rsa.EXIT_FAILED and "failed (2)" in res.message
    assert _git(origin, "rev-parse", "main") == before
    _assert_operator_untouched(operator)


def test_a_lost_push_race_is_retried_from_a_fresh_fetch(repos):
    origin, seed, operator = repos
    _advance_source(seed, "v2")
    raced = []

    def someone_else_pushes(attempt: int) -> None:
        if attempt == 1:
            _advance_source(seed, "v3")   # main moves between our fetch and our push
            raced.append(_git(origin, "rev-parse", "main"))

    res = _run(operator, push=True, before_push=someone_else_pushes)

    assert res.code == rsa.EXIT_OK, res.message
    # Nothing was overwritten: the other commit is our parent, and we regenerated from it.
    assert _git(origin, "rev-parse", "main^") == raced[0]
    assert _git(origin, "show", f"main:{ARTIFACT}").splitlines()[0] == "generated:v3"
    _assert_operator_untouched(operator)


def test_a_rejected_push_stops_without_retrying(repos):
    origin, seed, operator = repos
    _advance_source(seed, "v2")
    hook = origin / "hooks" / "pre-receive"
    hook.write_text("#!/bin/sh\necho 'protected branch: pushes need a PR' >&2\nexit 1\n")
    hook.chmod(0o755)
    before = _git(origin, "rev-parse", "main")
    calls = []

    res = _run(operator, push=True, before_push=calls.append)

    assert res.code == rsa.EXIT_PUSH_REJECTED and "protected branch" in res.message
    assert calls == [1]
    assert _git(origin, "rev-parse", "main") == before
    _assert_operator_untouched(operator)


def test_cli_entry_point_runs_as_a_script():
    """`python scripts/regenerate_settings_artifacts.py` (how the nightly wrapper
    calls it) must import its bootstrap; an in-process import can't catch that."""
    proc = subprocess.run(
        [sys.executable, str(Path(rsa.__file__)), "--help"],
        capture_output=True, text=True, timeout=60, check=False,
        env={"PATH": "/usr/bin:/bin", "NO_VENV_REEXEC": "1"},
    )
    assert proc.returncode == 0, proc.stderr
    assert "--push" in proc.stdout


def test_main_defaults_to_a_dry_run():
    import inspect
    src = inspect.getsource(rsa.main)
    assert 'add_argument("--push", action="store_true"' in src
    assert "push=args.push" in src


def test_real_artifact_set_matches_the_generators_outputs():
    from scripts import measure_settings_census as census
    from scripts import settings_liveness as sl
    repo = Path(rsa.REPO_ROOT)
    expected = {str(Path(census.JSON_OUT).relative_to(repo)),
                str(Path(census.MD_OUT).relative_to(repo)), sl.JSON_OUT_REL}
    assert set(rsa.ARTIFACTS) == expected
