#!/usr/bin/env python3
"""Bring a test-only checkout up to date before the nightly suite (opt-in).

Run by ``scripts/nightly_local_ci.sh`` first thing, only when ``NIGHTLY_CI_UPDATE=1``
or ``NIGHTLY_CI_REPORT_TO`` is set (in the installed plist of a Mac that does nothing but run the tests). **Never set it
on the Mac that runs the daemon**: that checkout is the live app, and pulling it here would
deploy code without the ``deploy-and-verify`` checks. This script refuses to run there when
the ``com.investyo.stack`` launchd job is installed.

1. The checkout must be on ``main`` with no uncommitted change to a tracked file.
2. ``git fetch origin main`` (``FETCH_ATTEMPTS`` tries).
3. ``git merge --ff-only origin/main``: never a merge commit, never a reset.
4. When ``requirements.txt`` differs from the one last installed (a stamp in ``.venv``),
   ``uv pip install -r requirements.txt``.

On any failure it changes nothing further, exits 1 and prints a ``local_ci.py``-style
summary with one failed step, ``update``. The wrapper then runs no test and records a red
night: a pass on old code would look like a pass on today's.
"""
from __future__ import annotations

import hashlib
import subprocess
import sys
import time
from pathlib import Path
from typing import List, Optional

_REPO_ROOT = Path(__file__).resolve().parent.parent
if __package__ in (None, ""):
    sys.path.insert(0, str(_REPO_ROOT))

FETCH_ATTEMPTS = 3
#: Explicit: a plain ``fetch origin main`` leaves origin/main stale in a single-branch clone
#: of another branch, and the merge below would then "succeed" on old code.
MAIN_REFSPEC = "+refs/heads/main:refs/remotes/origin/main"
FETCH_RETRY_SECONDS = 20
GIT_TIMEOUT = 300
INSTALL_TIMEOUT = 1800
STAMP_NAME = ".nightly_ci_requirements.sha256"
DAEMON_PLIST = Path("Library") / "LaunchAgents" / "com.investyo.stack.plist"


class UpdateError(RuntimeError):
    """The checkout was not brought up to date; the message says why."""


def _run(cmd: List[str], repo: Path, timeout: int) -> str:
    try:
        proc = subprocess.run(cmd, cwd=repo, capture_output=True, text=True, timeout=timeout,
                              stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        raise UpdateError(f"{' '.join(cmd[:3])} timed out after {timeout} s") from None
    except OSError as exc:
        raise UpdateError(f"{cmd[0]} could not run: {type(exc).__name__}") from None
    if proc.returncode != 0:
        tail = (proc.stderr.strip() or proc.stdout.strip()).splitlines()[-1:] or ["no output"]
        raise UpdateError(f"{' '.join(cmd[:3])} failed (exit {proc.returncode}): {tail[0][:200]}")
    return proc.stdout.strip()


def _fetch(repo: Path) -> None:
    for attempt in range(1, FETCH_ATTEMPTS + 1):
        try:
            _run(["git", "-c", "credential.interactive=false", "fetch", "--quiet", "origin", MAIN_REFSPEC],
                 repo, GIT_TIMEOUT)
            return
        except UpdateError as exc:
            if attempt == FETCH_ATTEMPTS:
                raise UpdateError(f"could not fetch origin/main in {attempt} tries: {exc}") from None
            time.sleep(FETCH_RETRY_SECONDS)


def _install(repo: Path) -> str:
    want = hashlib.sha256((repo / "requirements.txt").read_bytes()).hexdigest()
    stamp = repo / ".venv" / STAMP_NAME
    if stamp.is_file() and stamp.read_text(encoding="utf-8").strip() == want:
        return "dependencies unchanged"
    stamp.unlink(missing_ok=True)
    _run(["uv", "pip", "install", "--quiet", "--python", str(repo / ".venv" / "bin" / "python3"),
          "-r", "requirements.txt"], repo, INSTALL_TIMEOUT)
    stamp.write_text(want + "\n", encoding="utf-8")
    return "dependencies installed"


def update(repo: Path, home: Optional[Path] = None) -> str:
    """One line saying what happened. Raises ``UpdateError`` when not up to date."""
    if ((home or Path.home()) / DAEMON_PLIST).exists():
        raise UpdateError("this Mac runs the daemon (com.investyo.stack), so its checkout is the live "
                          "app; unset NIGHTLY_CI_UPDATE and NIGHTLY_CI_REPORT_TO here")
    branch = _run(["git", "rev-parse", "--abbrev-ref", "HEAD"], repo, 60)
    if branch != "main":
        raise UpdateError(f"the checkout is on {branch}, not main")
    if _run(["git", "status", "--porcelain", "--untracked-files=no"], repo, 120):
        raise UpdateError("the checkout has uncommitted changes; nothing was pulled or discarded")
    before = _run(["git", "rev-parse", "--short", "HEAD"], repo, 60)
    _fetch(repo)
    _run(["git", "merge", "--quiet", "--ff-only", "origin/main"], repo, GIT_TIMEOUT)
    # --ff-only also succeeds with local commits on top of main: that is not main.
    if _run(["git", "rev-parse", "HEAD"], repo, 60) != _run(["git", "rev-parse", "origin/main"], repo, 60):
        raise UpdateError("the checkout has commits that are not on origin/main")
    after = _run(["git", "rev-parse", "--short", "HEAD"], repo, 60)
    try:
        deps = _install(repo)
    except OSError as exc:
        raise UpdateError(f"dependencies not checked: {type(exc).__name__}") from None
    moved = f"already at {after}" if before == after else f"{before} -> {after}"
    return f"{moved}; {deps}"


def main() -> int:
    t0 = time.monotonic()
    try:
        print(f"checkout update: {update(_REPO_ROOT)}")
        return 0
    except UpdateError as exc:
        reason = " ".join(str(exc).split())
    print(f"checkout update: FAILED: {reason}")
    print("No test ran: a pass on old code would look like a pass on today's.")
    # scripts/local_ci.py's summary format, read by the notifier and pilots/testing_health.py.
    print("== summary")
    print(f"   {'update':<8}  {'FAIL':<8} {time.monotonic() - t0:7.1f}s  {reason}")
    print("== FAILED: update")
    return 1


if __name__ == "__main__":
    from scripts._bootstrap import bootstrap

    bootstrap()
    sys.exit(main())
