"""tests/_repo_walk.py: the one walker for whole-repo scans, and a guard that
whole-repo scans in tests/ use it.

Agent worktrees (``.claude/worktrees/*``, ``.gemini/worktrees/*``) are full
copies of the repo inside the checkout, sometimes on an old commit. A bare
``REPO_ROOT.rglob`` descends into them; on 2026-11-26 one stale probe worktree
broke four guards (store isolation x2, direct-yfinance, forward-test risk_skip)
on top of the RiskContext scan #1495 had fixed on its own.
"""

from __future__ import annotations

import ast
from pathlib import Path

from tests._repo_walk import REPO_ROOT, iter_repo_files

import pytest

TESTS_DIR = Path(__file__).resolve().parent


def _touch(path: Path, text: str = "") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _rel(paths, root: Path) -> set:
    return {p.relative_to(root).as_posix() for p in paths}


# ── The walker ───────────────────────────────────────────────────────────────

def test_prunes_a_worktree_with_a_git_file(tmp_path):
    _touch(tmp_path / "execution" / "real.py")
    # A git worktree marks itself with a .git FILE ("gitdir: ...").
    _touch(tmp_path / ".claude" / "worktrees" / "agent-x" / ".git", "gitdir: /elsewhere\n")
    _touch(tmp_path / ".claude" / "worktrees" / "agent-x" / "execution" / "copy.py")
    assert _rel(iter_repo_files("*.py", tmp_path), tmp_path) == {"execution/real.py"}


def test_prunes_a_nested_clone_with_a_git_directory_anywhere(tmp_path):
    _touch(tmp_path / "a.py")
    (tmp_path / "vendor" / "other_checkout" / ".git").mkdir(parents=True)
    _touch(tmp_path / "vendor" / "other_checkout" / "b.py")
    assert _rel(iter_repo_files("*.py", tmp_path), tmp_path) == {"a.py"}


def test_walks_ordinary_dot_directories_without_a_git_entry(tmp_path):
    """Pruning is structural (a .git entry), not by folder name: a dot-folder that
    is part of THIS checkout is still walked, so no scanner loses coverage."""
    _touch(tmp_path / ".claude" / "hooks" / "helper.py")
    _touch(tmp_path / ".gemini" / "notes.py")
    assert _rel(iter_repo_files("*.py", tmp_path), tmp_path) == {".claude/hooks/helper.py", ".gemini/notes.py"}


def test_skips_vcs_dependency_and_cache_directories(tmp_path):
    _touch(tmp_path / "keep.py")
    for junk in (".git/hooks/x.py", "webapp/node_modules/pkg/y.py", "pkg/__pycache__/z.py"):
        _touch(tmp_path / junk)
    assert _rel(iter_repo_files("*.py", tmp_path), tmp_path) == {"keep.py"}


def test_the_root_itself_is_walked_even_though_it_has_a_git_entry(tmp_path):
    (tmp_path / ".git").mkdir()
    _touch(tmp_path / "top.py")
    assert _rel(iter_repo_files("*.py", tmp_path), tmp_path) == {"top.py"}


def test_pattern_matches_the_file_name_like_rglob(tmp_path):
    _touch(tmp_path / "data" / "paper_account_store.py")
    _touch(tmp_path / "data" / "store_utils.py")
    _touch(tmp_path / "readme.md")
    assert _rel(iter_repo_files("*_store.py", tmp_path), tmp_path) == {"data/paper_account_store.py"}
    assert _rel(iter_repo_files("*.md", tmp_path), tmp_path) == {"readme.md"}


def test_results_are_sorted_and_default_to_the_repo(tmp_path):
    _touch(tmp_path / "b.py")
    _touch(tmp_path / "a.py")
    files = iter_repo_files("*.py", tmp_path)
    assert files == sorted(files)
    assert Path(__file__).resolve() in {p.resolve() for p in iter_repo_files("test_repo_walk.py")}
    assert REPO_ROOT == TESTS_DIR.parent


# ── Guard: whole-repo scans in tests/ go through the walker ─────────────────

_REPO_ROOT_NAMES = {"REPO_ROOT", "_REPO_ROOT"}


def _is_this_file_path(node: ast.AST) -> bool:
    """``Path(__file__)`` or ``Path(__file__).resolve()``."""
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "resolve":
        node = node.func.value
    if not isinstance(node, ast.Call):
        return False
    # ``Path(...)`` or ``pathlib.Path(...)``: the attribute form slipped past this
    # guard until 2026-12-02 (two scanners wrote ``pathlib.Path(__file__)`` and the
    # nightly then walked the agent worktrees under .claude/worktrees).
    func = node.func
    is_path = (getattr(func, "id", None) == "Path"
               or (isinstance(func, ast.Attribute) and func.attr == "Path"))
    return is_path and any(isinstance(a, ast.Name) and a.id == "__file__" for a in node.args)


def _is_repo_root_expr(node: ast.AST, aliases: set) -> bool:
    """``REPO_ROOT``, a local alias of it, ``Path(__file__)[.resolve()].parent.parent``
    or ``Path(__file__)[.resolve()].parents[1]`` (test files sit one level below the root)."""
    if isinstance(node, ast.Name):
        return node.id in _REPO_ROOT_NAMES or node.id in aliases
    if isinstance(node, ast.Attribute) and node.attr == "parent":
        inner = node.value
        return isinstance(inner, ast.Attribute) and inner.attr == "parent" and _is_this_file_path(inner.value)
    if (isinstance(node, ast.Subscript) and isinstance(node.value, ast.Attribute)
            and node.value.attr == "parents" and isinstance(node.slice, ast.Constant)
            and node.slice.value == 1):
        return _is_this_file_path(node.value.value)
    return False


def _direct_repo_walks(source: str) -> list:
    """Line numbers of ``<repo root>.rglob(...)`` / ``os.walk(<repo root>)`` calls.

    A local name assigned from a repo-root expression counts as one (e.g.
    ``root = Path(__file__).resolve().parent.parent`` then ``root.rglob``)."""
    tree = ast.parse(source)
    aliases: set = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and _is_repo_root_expr(node.value, aliases):
            aliases.update(t.id for t in node.targets if isinstance(t, ast.Name))
    hits = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
            continue
        if node.func.attr == "rglob" and _is_repo_root_expr(node.func.value, aliases):
            hits.append(node.lineno)
        elif (node.func.attr == "walk" and isinstance(node.func.value, ast.Name)
              and node.func.value.id == "os" and node.args
              and _is_repo_root_expr(node.args[0], aliases)):
            hits.append(node.lineno)
    return sorted(hits)


def test_guard_detects_each_direct_walk_form():
    src = (
        "import os\nfrom pathlib import Path\n"
        "REPO_ROOT = Path(__file__).parent.parent\n"
        "a = list(REPO_ROOT.rglob('*.py'))\n"                                 # 4
        "b = list(os.walk(REPO_ROOT))\n"                                       # 5
        "root = Path(__file__).resolve().parent.parent\n"
        "c = list(root.rglob('*.py'))\n"                                       # 7
        "d = list(Path(__file__).parent.parent.rglob('*.py'))\n"               # 8
        "e = list((REPO_ROOT / 'tests').rglob('*.py'))\n"                      # subdir: fine
        "f = list(Path('/tmp').rglob('*.py'))\n"                               # not the repo: fine
        "g = list(Path(__file__).resolve().parents[1].rglob('*.py'))\n"        # 11
        "import pathlib\n"
        "_REPO = pathlib.Path(__file__).resolve().parent.parent\n"
        "h = list(_REPO.rglob('*.py'))\n"                                     # 14
        "i = list(pathlib.Path(__file__).parents[1].rglob('*.py'))\n"         # 15
    )
    assert _direct_repo_walks(src) == [4, 5, 7, 8, 11, 14, 15]


@pytest.mark.repo_guard
def test_no_test_walks_the_whole_repo_directly():
    offenders = []
    for path in sorted(TESTS_DIR.rglob("*.py")):
        if path.name in {"_repo_walk.py", "test_repo_walk.py"}:
            continue
        try:
            lines = _direct_repo_walks(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        offenders += [f"{path.relative_to(REPO_ROOT).as_posix()}:{n}" for n in lines]
    assert not offenders, (
        f"{offenders} walk the whole repo with rglob/os.walk. Agent worktrees inside the "
        "checkout (.claude/worktrees, .gemini/worktrees) are full, sometimes stale copies "
        "of the repo; use tests._repo_walk.iter_repo_files, which skips other checkouts."
    )
