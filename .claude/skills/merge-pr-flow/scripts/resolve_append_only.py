#!/usr/bin/env python3
"""Resolve rebase conflicts in append-only docs by keeping both sides.

    python .claude/skills/merge-pr-flow/scripts/resolve_append_only.py <file> [<file> ...]
    python .claude/skills/merge-pr-flow/scripts/resolve_append_only.py --list      # conflicted files + verdict

For each conflict hunk it keeps the upstream side (main, "HEAD" during a
rebase) first and then the side being replayed (your commit). A diff3 base
section (``|||||||``) is dropped. This is only correct for files whose rows or
notes are append-only: each side added its own lines in the same spot, and both
belong. Anywhere else, "keep both" can silently duplicate or contradict code, so
other paths are refused unless you pass --allow-any after reading the hunk.

Exit 0 when every named file resolved with no markers left; 1 otherwise. It
does not `git add` anything: re-read the result, then add it by name.
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
import sys
from pathlib import Path

APPEND_ONLY = (
    "docs/known_issues/README.md",
    "docs/VALIDATION_STRATEGY_FIX_LOG.md",
    "docs/FEATURE_TIER_HISTORY.md",
    "docs/architecture/testing.md",
    "docs/experiments/*.md",
    "docs/incident_log.md",
    "legacy/README.md",
)

HUNK = re.compile(
    r"^<<<<<<< [^\n]*\n(?P<ours>.*?)"
    r"(?:^\|\|\|\|\|\|\| [^\n]*\n.*?)?"
    r"^=======\n(?P<theirs>.*?)^>>>>>>> [^\n]*\n",
    re.DOTALL | re.MULTILINE,
)
MARKER = re.compile(r"^(<<<<<<<|=======$|>>>>>>>|\|\|\|\|\|\|\|)", re.MULTILINE)


def is_append_only(path: str) -> bool:
    return any(fnmatch.fnmatch(path, pat) for pat in APPEND_ONLY)


def resolve(path: Path) -> int:
    text = path.read_text(encoding="utf-8")
    new, n = HUNK.subn(lambda m: m.group("ours") + m.group("theirs"), text)
    if n == 0:
        print(f"{path}: no conflict hunks found")
        return 0 if not MARKER.search(text) else 1
    if MARKER.search(new):
        print(f"{path}: markers remain after {n} hunk(s); resolve by hand")
        return 1
    path.write_text(new, encoding="utf-8")
    print(f"{path}: {n} hunk(s) resolved, both sides kept (upstream first)")
    return 0


def conflicted() -> list:
    out = subprocess.run(["git", "diff", "--name-only", "--diff-filter=U"],
                         check=False, capture_output=True, text=True, timeout=60)
    return [p for p in out.stdout.splitlines() if p]


def main(argv: list) -> int:
    if argv == ["--list"]:
        for p in conflicted():
            print(f"{'append-only: script OK' if is_append_only(p) else 'CODE/OTHER: resolve by hand':<30} {p}")
        return 0
    allow_any = "--allow-any" in argv
    files = [a for a in argv if a != "--allow-any"]
    if not files:
        print(__doc__)
        return 1
    rc = 0
    for f in files:
        if not is_append_only(f) and not allow_any:
            print(f"{f}: refused, not an append-only doc (read the hunk; pass --allow-any only if both sides "
                  f"truly belong)")
            rc = 1
            continue
        rc |= resolve(Path(f))
    return rc


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
