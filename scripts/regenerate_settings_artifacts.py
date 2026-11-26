"""
scripts/regenerate_settings_artifacts.py
========================================
Refresh the generated settings artifacts on ``main``, once a night, so pull
requests never have to.

The three files
---------------
``docs/settings_field_census.json`` / ``.md`` (``scripts/measure_settings_census.py``)
and ``docs/settings_liveness.json`` (``scripts/settings_liveness.py``) record
repo-wide facts: how many production ``.py`` files were scanned, and file:line
positions of settings reads. Almost any PR changes those facts, so when every
PR regenerated them, any two open PRs conflicted on them and main kept going
red on a stale copy (#1442 "fix red main"; see
``docs/known_issues/generated_settings_artifacts_pr_conflicts_2026_11.md``).
Now PRs leave them alone, their freshness tests run only when
``STOCKPY_CHECK_GENERATED_ARTIFACTS=1``, and this script brings main up to date.

What one run does
-----------------
1. ``git fetch <remote> <branch>`` in the checkout this script lives in.
2. ``git worktree add --detach`` a throwaway worktree of ``<remote>/<branch>``.
   The operator's own checkout (its branch, index and uncommitted work) is
   never read from or written to.
3. Run the two freshness tests in the worktree (with
   ``STOCKPY_CHECK_GENERATED_ARTIFACTS=1``, this checkout's ``.venv``
   interpreter and ``NO_VENV_REEXEC=1``, since a worktree has no ``.venv``).
   If they pass, main is fresh: stop. They define "stale", not a byte diff:
   ``meta.git_commit`` changes on every commit and they ignore it, so a byte
   diff would push a pointless commit every night.
4. Otherwise run both generators inside the worktree.
5. If anything OTHER than the three artifacts changed, stop without
   committing (exit 3). This is the safety invariant for an unattended push.
6. Re-run the freshness tests as a self-check; stop on failure (exit 1).
7. With ``--push``: commit only the three files and ``git push <remote>
   HEAD:<branch>`` (never forced). A push rejected because the branch moved is
   retried once from a fresh fetch; any other rejection (branch protection,
   auth) stops with exit 4 and the git message.
8. Remove the worktree, whatever happened.

Without ``--push`` it is a dry run: it reports what would change and pushes nothing.

Run by ``scripts/nightly_local_ci.sh`` (``NIGHTLY_REGEN_SETTINGS_ARTIFACTS=0``
turns that off); see ``docs/RUNBOOK.md`` §5.1b.

Exit codes: 0 fresh or pushed (or dry run), 1 a step failed, 3 an unexpected
file changed, 4 the push was rejected.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
# Run as `python scripts/regenerate_settings_artifacts.py`, sys.path[0] is scripts/,
# so `from scripts._bootstrap import ...` needs the repo root on the path (as in
# the sibling scripts).
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

ARTIFACTS: tuple[str, ...] = (
    "docs/settings_field_census.json",
    "docs/settings_field_census.md",
    "docs/settings_liveness.json",
)
GENERATORS: tuple[tuple[str, ...], ...] = (
    ("scripts/measure_settings_census.py", "--write", "--quiet"),
    ("scripts/settings_liveness.py", "--write"),
)
FRESHNESS_TESTS: tuple[str, ...] = (
    "tests/test_measure_settings_census.py::TestCommittedArtifactIsFresh",
    "tests/test_settings_liveness.py::TestCommittedArtifactIsFresh",
)
# Tests that are not freshness guards but whose subject is what the artifacts record. They now
# compute liveness / census live (tests/_live_settings_artifacts.py), so a new artifact cannot turn
# them red by itself; they are in the push gate anyway so the nightly job never lands a tree on
# which a settings guardrail is already failing (it would otherwise surface on an unrelated PR).
DEPENDENT_TESTS: tuple[str, ...] = (
    "tests/test_settings_keysets.py::TestLivenessCrossReference",
    "tests/test_settings_keysets.py::TestHandSetMarkerDrift",
    "tests/test_settings_reference.py::TestSettingsReferenceEndpoint::test_no_no_op_promoted_to_tunables",
    "tests/test_settings_reference.py::TestSettingsReferenceEndpoint::test_no_no_op_in_reference_write_index_live",
    "tests/test_settings_reference.py::TestReferenceWriteIndexDerivation",
)
VERIFY_TESTS: tuple[str, ...] = (*FRESHNESS_TESTS, *DEPENDENT_TESTS)
CHECK_ENV = "STOCKPY_CHECK_GENERATED_ARTIFACTS"
COMMIT_SUBJECT = "chore: nightly regeneration of settings census/liveness artifacts"

EXIT_OK = 0
EXIT_FAILED = 1
EXIT_UNEXPECTED_DIFF = 3
EXIT_PUSH_REJECTED = 4

GIT_TIMEOUT = 120
STEP_TIMEOUT = 900
MAX_ATTEMPTS = 2

# Substrings git prints when a push lost a race (the branch moved since the fetch).
_RETRYABLE_PUSH = ("non-fast-forward", "fetch first", "stale info")


@dataclass
class Result:
    code: int
    message: str
    pushed_sha: str | None = None
    changed: list[str] = field(default_factory=list)


def _log(msg: str) -> None:
    print(f"[regenerate_settings_artifacts] {msg}", flush=True)


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True, text=True, timeout=GIT_TIMEOUT, check=False,
    )
    if check and proc.returncode != 0:
        raise RuntimeError(f"git {' '.join(args)} failed ({proc.returncode}): {proc.stderr.strip()}")
    return proc


def _changed_paths(worktree: Path) -> list[str]:
    out = _git(worktree, "status", "--porcelain", "--untracked-files=all").stdout
    return sorted(line[3:].strip() for line in out.splitlines() if line.strip())


def _run_step(cmd: Sequence[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(list(cmd), cwd=str(cwd), env=env, capture_output=True,
                          text=True, timeout=STEP_TIMEOUT, check=False)


def _default_python() -> str:
    venv = REPO_ROOT / ".venv" / "bin" / "python3"
    return str(venv) if venv.exists() else sys.executable


def regenerate(
    repo: Path = REPO_ROOT,
    *,
    remote: str = "origin",
    branch: str = "main",
    push: bool = False,
    python: str | None = None,
    generators: Sequence[Sequence[str]] = GENERATORS,
    verify_cmd: Sequence[str] | None = None,
    artifacts: Sequence[str] = ARTIFACTS,
    before_push: Callable[[int], None] | None = None,
) -> Result:
    """One regeneration run (see the module docstring). ``generators`` entries
    and ``verify_cmd`` run inside the worktree; ``before_push`` is a test hook
    called with the attempt number right before each push."""
    python = python or _default_python()
    if verify_cmd is None:
        # Staleness is decided by the freshness tests alone: a dependent test that fails
        # for an unrelated reason must not read as "artifacts are stale". The wider set
        # gates the push below.
        stale_cmd: Sequence[str] = (python, "-m", "pytest", *FRESHNESS_TESTS, "-q",
                                    "-p", "no:cacheprovider")
        verify_cmd = (python, "-m", "pytest", *VERIFY_TESTS, "-q", "-p", "no:cacheprovider")
    else:
        stale_cmd = verify_cmd
    allowed = set(artifacts)
    env = {**os.environ, "NO_VENV_REEXEC": "1", CHECK_ENV: "1"}

    for attempt in range(1, MAX_ATTEMPTS + 1):
        try:
            _git(repo, "fetch", "--quiet", remote, branch)
        except RuntimeError as exc:
            return Result(EXIT_FAILED, f"fetch failed: {exc}")
        base = _git(repo, "rev-parse", f"{remote}/{branch}").stdout.strip()
        worktree = Path(tempfile.mkdtemp(prefix="stockpy_settings_regen_"))
        try:
            _git(repo, "worktree", "add", "--quiet", "--detach", str(worktree), base)
            _log(f"attempt {attempt}: worktree of {remote}/{branch} @ {base[:12]}")

            # "Stale" means what the freshness tests say it means, not "a fresh run
            # differs byte for byte": meta.git_commit changes on every commit by
            # design and those tests ignore it, so a byte diff would commit every night.
            if _run_step(stale_cmd, worktree, env).returncode == 0:
                return Result(EXIT_OK, f"already fresh at {base[:12]}; nothing to commit")

            for gen in generators:
                proc = _run_step([python, *gen], worktree, env)
                if proc.returncode != 0:
                    return Result(EXIT_FAILED, f"{' '.join(gen)} failed ({proc.returncode}): "
                                               f"{(proc.stderr or proc.stdout).strip()[-2000:]}")

            changed = _changed_paths(worktree)
            if not changed:
                # The freshness tests failed, yet regenerating changed nothing: the
                # tests or the generators are broken, and a commit could not fix it.
                return Result(EXIT_FAILED, "freshness check fails but regenerating changed "
                                           "nothing; the check or a generator is broken")
            unexpected = [p for p in changed if p not in allowed]
            if unexpected:
                return Result(EXIT_UNEXPECTED_DIFF,
                              f"refusing to commit: files outside the artifact set changed: {unexpected}",
                              changed=changed)

            proc = _run_step(verify_cmd, worktree, env)
            if proc.returncode != 0:
                return Result(EXIT_FAILED, "freshness check failed after regenerating (the pre-push gate also runs the "
                                           "dependent settings tests): "
                                           f"{(proc.stdout or proc.stderr).strip()[-2000:]}",
                              changed=changed)

            if not push:
                return Result(EXIT_OK, f"dry run: would commit {changed} on {base[:12]}", changed=changed)

            _git(worktree, "add", "--", *changed)
            _git(worktree, "commit", "--quiet", "-m", COMMIT_SUBJECT, "-m",
                 f"Regenerated by scripts/regenerate_settings_artifacts.py on {remote}/{branch} "
                 f"@ {base[:12]}. Only these generated files changed: {', '.join(changed)}.")
            sha = _git(worktree, "rev-parse", "HEAD").stdout.strip()

            if before_push is not None:
                before_push(attempt)
            proc = _git(worktree, "push", "--quiet", remote, f"HEAD:refs/heads/{branch}", check=False)
            if proc.returncode == 0:
                return Result(EXIT_OK, f"pushed {sha[:12]} to {remote}/{branch}",
                              pushed_sha=sha, changed=changed)
            err = proc.stderr.strip()
            if any(s in err for s in _RETRYABLE_PUSH) and attempt < MAX_ATTEMPTS:
                _log(f"push lost a race ({remote}/{branch} moved); retrying from a fresh fetch")
                continue
            return Result(EXIT_PUSH_REJECTED, f"push rejected: {err[-2000:]}", changed=changed)
        except (RuntimeError, subprocess.TimeoutExpired) as exc:
            return Result(EXIT_FAILED, str(exc))
        finally:
            _git(repo, "worktree", "remove", "--force", str(worktree), check=False)
            shutil.rmtree(worktree, ignore_errors=True)
            _git(repo, "worktree", "prune", check=False)

    return Result(EXIT_PUSH_REJECTED, f"push still behind after {MAX_ATTEMPTS} attempts")


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0] if __doc__ else None)
    ap.add_argument("--push", action="store_true",
                    help="commit and push the refreshed artifacts (default: dry run)")
    ap.add_argument("--remote", default="origin")
    ap.add_argument("--branch", default="main")
    args = ap.parse_args(argv)

    result = regenerate(remote=args.remote, branch=args.branch, push=args.push)
    _log(f"exit={result.code}: {result.message}")
    return result.code


if __name__ == "__main__":
    # Venv re-exec + .env loading, like every scripts/ entry point.
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
