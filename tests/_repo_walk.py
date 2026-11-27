"""One repo walker for the tests that scan the whole source tree.

Why this exists: agents (Claude Code, Antigravity) create git worktrees INSIDE
the main checkout -- ``.claude/worktrees/<agent>/``, ``.gemini/worktrees/...``
-- and each one is a full copy of the repo, sometimes on a much older commit.
A scanner that walks ``REPO_ROOT`` with a bare ``rglob`` descends into those
copies: an allowlist guard then reports the copies as unknown files, and a
"no file may do X" guard trips on another checkout's outdated code. Each
scanner used to keep its own ad-hoc skip list (``.claude``, ``.gemini``,
``worktrees``, dot-dirs...), so a worktree in a folder nobody listed still
broke them (2026-11-26: four guards failed with one stale probe worktree).

The rule here is structural, not a list of names: a nested directory that has
its own ``.git`` entry (a worktree has a ``.git`` FILE, a nested clone a
``.git`` directory) is a different checkout, so the walk never enters it.
Callers keep their own exclusions on top; this helper only adds the pruning
every whole-repo scan needs. ``tests/test_repo_walk.py`` pins the behavior and
guards that whole-repo scans in ``tests/`` go through here.
"""

from __future__ import annotations

import fnmatch
import os
from pathlib import Path
from typing import List, Union

REPO_ROOT = Path(__file__).resolve().parent.parent

#: Never source code for this repo, at any depth.
ALWAYS_PRUNED_DIRS = frozenset({".git", "node_modules", "__pycache__"})


def is_separate_checkout(directory: Path, root: Path) -> bool:
    """True when ``directory`` (below ``root``) is another git checkout."""
    try:
        return directory.resolve() != root.resolve() and (directory / ".git").exists()
    except OSError:
        return False


def iter_repo_files(pattern: str = "*.py", root: Union[Path, str, None] = None) -> List[Path]:
    """Every file under ``root`` (default: the repo) whose NAME matches
    ``pattern``, sorted, skipping other git checkouts and ``ALWAYS_PRUNED_DIRS``.

    ``pattern`` is matched against the file name only (``"*.py"``,
    ``"*_store.py"``), like ``Path.rglob``'s last segment. Symlinked
    directories are not followed (``os.walk`` default)."""
    base = Path(root) if root is not None else REPO_ROOT
    found: List[Path] = []
    for dirpath, dirnames, filenames in os.walk(base):
        here = Path(dirpath)
        dirnames[:] = sorted(
            d for d in dirnames
            if d not in ALWAYS_PRUNED_DIRS and not is_separate_checkout(here / d, base)
        )
        for name in filenames:
            if fnmatch.fnmatchcase(name, pattern):
                found.append(here / name)
    return sorted(found)
