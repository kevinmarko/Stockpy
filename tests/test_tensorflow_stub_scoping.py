"""No test module writes ``sys.modules`` at module level.

History: the CNN-LSTM tests used to write fake ``tensorflow`` modules into
``sys.modules`` (and mocks onto ``cnn_lstm_worker`` / ``forecasting_engine``) at
module level. pytest imports every test module at collection time, so the fake
stayed for every later test in the worker (``importlib.util.find_spec("tensorflow")``
reported TensorFlow as installed and ``TENSORFLOW_AVAILABLE`` stayed ``True``;
``docs/known_issues/tensorflow_test_stub_leak_2026_11.md``). The CNN-LSTM forecaster
is archived (2026-12), and with it those tests and the scoping helper
(``legacy/tests/_tensorflow_stub.py``), but the rule they taught stays: a module-level
``sys.modules`` write is never undone, so an AST guard fails any test module that has one.
Install fakes from a fixture (``monkeypatch.setitem``) instead.
"""
from __future__ import annotations

import ast
import importlib.machinery
import importlib.util
from pathlib import Path

import pytest


def _tensorflow_on_disk() -> bool:
    return importlib.machinery.PathFinder.find_spec("tensorflow") is not None


def test_find_spec_matches_what_is_on_disk():
    # The symptom a leaked fake produced: find_spec returns
    # sys.modules[name].__spec__ when the module is present.
    assert (importlib.util.find_spec("tensorflow") is not None) is _tensorflow_on_disk()


def _module_level_statements(body):
    """Statements that run at import: the module body and the bodies of
    if/for/while/with/try blocks and classes in it, but not function bodies."""
    for node in body:
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for field in ("body", "orelse", "finalbody"):
            yield from _module_level_statements(getattr(node, field, []) or [])
        for handler in getattr(node, "handlers", []) or []:
            yield from _module_level_statements(handler.body)


def _is_sys_modules(node) -> bool:
    return (
        isinstance(node, ast.Attribute)
        and node.attr == "modules"
        and isinstance(node.value, ast.Name)
        and node.value.id == "sys"
    )


def _writes_sys_modules(stmt) -> bool:
    targets = []
    if isinstance(stmt, ast.Assign):
        targets = stmt.targets
    elif isinstance(stmt, (ast.AugAssign, ast.AnnAssign)):
        targets = [stmt.target]
    elif isinstance(stmt, ast.Delete):
        targets = stmt.targets
    if any(isinstance(t, ast.Subscript) and _is_sys_modules(t.value) for t in targets):
        return True
    if isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Call):
        func = stmt.value.func
        return (
            isinstance(func, ast.Attribute)
            and _is_sys_modules(func.value)
            and func.attr in {"update", "setdefault", "pop", "__setitem__", "__delitem__"}
        )
    return False


@pytest.mark.repo_guard
def test_no_test_module_writes_sys_modules_at_module_level():
    """A module-level write is never undone, and collection runs every test
    module's top-level code before any test, so it reaches every later test in
    the worker. Install fakes from a fixture (monkeypatch.setitem,
    or a module-scoped fixture that restores them for a module-wide one). Code inside a child-process
    script string is not parsed, so those stay allowed."""
    tests_dir = Path(__file__).resolve().parent
    offenders = []
    for path in sorted(tests_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for stmt in _module_level_statements(tree.body):
            if _writes_sys_modules(stmt):
                offenders.append(f"{path.relative_to(tests_dir.parent)}:{stmt.lineno}")
    assert not offenders, "module-level sys.modules writes: " + ", ".join(offenders)
