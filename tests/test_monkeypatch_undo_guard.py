"""No test calls ``undo()`` on pytest's ``monkeypatch`` fixture.

``monkeypatch.undo()`` reverts *every* patch made through that test's
``monkeypatch``, including the ones the root ``conftest.py`` autouse fixtures
made with the same fixture: the features-off settings baseline and the
DB / ``OUTPUT_DIR`` / store isolation redirects. Code that runs after the
undo sees the real settings and can reach the operator's live stores
(``docs/known_issues/pr872_live_db_test_contamination_2026.md``). Earlier
tests in the same file hid it: ``test_paper_pipeline_regime_skip.py`` passed
as a file and failed when one test ran alone.

To undo only some patches, make them on a nested instance::

    with monkeypatch.context() as m:
        m.setattr(module, "name", fake)
        ...                      # fake in place
    ...                          # fake gone, conftest baseline intact

A trailing ``monkeypatch.undo()`` is not useful either (fixture teardown
already undoes everything), so the guard forbids the call outright. A
standalone ``pytest.MonkeyPatch()`` instance (e.g. in a module-scoped
fixture) owns only its own patches and is not flagged.
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
_REPO_ROOT = _TESTS_DIR.parent

# "relative/path.py::function_name" -> the reviewed reason it is safe.
ALLOWLIST: Dict[str, str] = {}

_FIXTURE_NAME = "monkeypatch"


def _function_params(fn: ast.AST) -> set:
    args = fn.args  # type: ignore[attr-defined]
    return {a.arg for a in (*args.posonlyargs, *args.args, *args.kwonlyargs)}


def _is_fixture_ref(node: ast.AST, aliases: set) -> bool:
    if isinstance(node, ast.Name):
        return node.id in aliases
    # self.monkeypatch / obj.monkeypatch: a stored reference to the fixture
    return isinstance(node, ast.Attribute) and node.attr == _FIXTURE_NAME


def find_fixture_undo_calls(source: str) -> List[Tuple[str, int]]:
    """``(function_name, lineno)`` of each ``undo()`` on the monkeypatch fixture."""
    tree = ast.parse(source)
    found: List[Tuple[str, int]] = []
    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        aliases = {_FIXTURE_NAME} & _function_params(fn)
        # mp = monkeypatch (simple aliases inside this function)
        for node in ast.walk(fn):
            if (isinstance(node, ast.Assign) and isinstance(node.value, ast.Name)
                    and node.value.id in aliases):
                aliases |= {t.id for t in node.targets if isinstance(t, ast.Name)}
        for node in ast.walk(fn):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "undo" and not node.args
                    and _is_fixture_ref(node.func.value, aliases)):
                found.append((fn.name, node.lineno))
    return found


def test_detector_flags_fixture_undo_and_ignores_own_instances():
    src = (
        "import pytest\n"
        "def test_a(monkeypatch):\n"
        "    monkeypatch.setattr(x, 'y', 1)\n"
        "    monkeypatch.undo()\n"
        "def _helper(monkeypatch):\n"
        "    mp = monkeypatch\n"
        "    mp.undo()\n"
        "class T:\n"
        "    def test_b(self):\n"
        "        self.monkeypatch.undo()\n"
        "def test_ok(monkeypatch):\n"
        "    with monkeypatch.context() as m:\n"
        "        m.setattr(x, 'y', 1)\n"
        "    own = pytest.MonkeyPatch()\n"
        "    own.undo()\n"
        "def fixture_ok():\n"
        "    mp = pytest.MonkeyPatch()\n"
        "    yield\n"
        "    mp.undo()\n"
    )
    assert find_fixture_undo_calls(src) == [("test_a", 4), ("_helper", 7), ("test_b", 10)]


@pytest.mark.repo_guard
def test_no_test_undoes_the_monkeypatch_fixture():
    offenders = []
    seen_allowlisted = set()
    for path in sorted(_TESTS_DIR.rglob("*.py")):
        rel = path.relative_to(_REPO_ROOT).as_posix()
        for fn_name, lineno in find_fixture_undo_calls(path.read_text(encoding="utf-8")):
            key = f"{rel}::{fn_name}"
            if key in ALLOWLIST:
                seen_allowlisted.add(key)
                continue
            offenders.append(f"{rel}:{lineno} in {fn_name}()")
    assert not offenders, (
        "monkeypatch.undo() also reverts the root conftest's isolation and "
        "features-off baseline; scope the patches to undo with "
        "`with monkeypatch.context() as m:` instead:\n  " + "\n  ".join(offenders)
    )
    stale = set(ALLOWLIST) - seen_allowlisted
    assert not stale, f"allowlist entries with no matching call (remove them): {sorted(stale)}"
