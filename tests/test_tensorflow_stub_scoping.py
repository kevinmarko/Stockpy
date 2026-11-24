"""The fake TensorFlow in the CNN-LSTM tests stays inside the module that uses it.

``tests/test_cnn_lstm_worker.py``, ``tests/test_lstm_attention_worker.py`` and
``tests/test_forecasting_lookahead.py`` used to write their ``tensorflow``
stubs into ``sys.modules`` (and their mocks onto ``cnn_lstm_worker`` /
``forecasting_engine``) at module level. pytest imports every test module at
collection time, so the fake stayed for every later test in the worker:
``importlib.util.find_spec("tensorflow")`` reported TensorFlow as installed
and both modules' ``TENSORFLOW_AVAILABLE`` stayed ``True``
(``docs/known_issues/tensorflow_test_stub_leak_2026_11.md``). Each now scopes
them with ``tests/_tensorflow_stub.py`` from a module-scoped fixture.

The first tests import the three modules, which is what collection does, and
check that nothing fake is left afterwards. The last one is an AST guard: no
test module may write ``sys.modules`` at module level.
"""
from __future__ import annotations

import ast
import importlib
import importlib.machinery
import importlib.util
import sys
from pathlib import Path

import pytest

import cnn_lstm_worker
import forecasting_engine

_STUB_MODULES = (
    "tests.test_cnn_lstm_worker",
    "tests.test_lstm_attention_worker",
    "tests.test_forecasting_lookahead",
)


@pytest.fixture(scope="module")
def stub_test_modules():
    return [importlib.import_module(name) for name in _STUB_MODULES]


def _tensorflow_on_disk() -> bool:
    return importlib.machinery.PathFinder.find_spec("tensorflow") is not None


def test_importing_the_stub_modules_leaves_no_fake_in_sys_modules(stub_test_modules):
    for module in stub_test_modules:
        for name, fake in module._TF_STUBS.items():
            # Snapshot first: a thread another test left running can import a
            # module mid-scan ("dictionary changed size during iteration").
            leaked = [key for key, value in list(sys.modules.items()) if value is fake]
            assert not leaked, (
                f"{module.__name__}'s fake {name!r} is still in sys.modules as {leaked}"
            )


def test_find_spec_matches_what_is_on_disk(stub_test_modules):
    # The symptom that broke tests/test_tensorflow_lazy_import.py: find_spec
    # returns sys.modules[name].__spec__ when the module is present.
    assert (importlib.util.find_spec("tensorflow") is not None) is _tensorflow_on_disk()


def test_engine_modules_keep_their_own_names(stub_test_modules):
    targets = {
        "tests.test_cnn_lstm_worker": (cnn_lstm_worker, "_WORKER_BINDINGS"),
        "tests.test_lstm_attention_worker": (cnn_lstm_worker, "_WORKER_BINDINGS"),
        "tests.test_forecasting_lookahead": (forecasting_engine, "_ENGINE_BINDINGS"),
    }
    for module in stub_test_modules:
        target, attr = targets[module.__name__]
        for name, mock in getattr(module, attr).items():
            if name == "TENSORFLOW_AVAILABLE":
                continue  # a bool: identity means nothing, see the next test
            assert getattr(target, name, None) is not mock, (
                f"{module.__name__} left its mock bound as {target.__name__}.{name}"
            )


def test_availability_flags_are_false_without_tensorflow(stub_test_modules):
    if _tensorflow_on_disk():
        pytest.skip("TensorFlow is installed: True is the honest value")
    assert cnn_lstm_worker.TENSORFLOW_AVAILABLE is False
    assert forecasting_engine.TENSORFLOW_AVAILABLE is False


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


def test_no_test_module_writes_sys_modules_at_module_level():
    """A module-level write is never undone, and collection runs every test
    module's top-level code before any test, so it reaches every later test in
    the worker. Install fakes from a fixture (monkeypatch.setitem, or
    tests/_tensorflow_stub.py for a module-wide one). Code inside a child-process
    script string is not parsed, so those stay allowed."""
    tests_dir = Path(__file__).resolve().parent
    offenders = []
    for path in sorted(tests_dir.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for stmt in _module_level_statements(tree.body):
            if _writes_sys_modules(stmt):
                offenders.append(f"{path.relative_to(tests_dir.parent)}:{stmt.lineno}")
    assert not offenders, "module-level sys.modules writes: " + ", ".join(offenders)
