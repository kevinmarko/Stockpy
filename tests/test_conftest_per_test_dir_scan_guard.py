"""Per-test autouse fixtures must not call ``tmp_path_factory.mktemp``.

``mktemp(name)`` numbers its directory by scanning every entry already in the
worker's base temp dir (``_pytest.pathlib.make_numbered_dir`` ->
``find_prefixed``). That dir gets one entry per test (``tmp_path``) plus one
per ``mktemp`` call, so a per-test ``mktemp`` makes every later test in the
worker scan a longer list: the per-test fixture cost grows with the number of
tests already run. The root ``conftest.py`` used to call it twice per test
(runtime-flags store, Robinhood login lock); 4000 trivial tests took 65 s
instead of 26 s, with sys time 22 s instead of 5 s, and an xdist worker of the
full suite runs ~4.7k tests.

``conftest.py::_fresh_per_test_dir`` gives the same thing (a fresh, empty,
unique directory under pytest's base temp dir) with an O(1) ``mkdir``. This
file pins that (a) no function-scoped autouse fixture in a conftest calls
``mktemp`` again, and (b) the helper and the two fixtures that use it still
hand each test its own empty directory under the base temp dir.

Session/module-scoped fixtures may call ``mktemp``: they run once.
"""
from __future__ import annotations

import ast
import os
from pathlib import Path
from typing import List, Tuple

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CONFTESTS = (_REPO_ROOT / "conftest.py", _REPO_ROOT / "tests" / "conftest.py")


def _is_function_scoped_autouse(fn: ast.AST) -> bool:
    """True for a ``@pytest.fixture(autouse=True)`` with no wider ``scope=``."""
    for dec in getattr(fn, "decorator_list", ()):
        if not isinstance(dec, ast.Call):
            continue
        func = dec.func
        name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
        if name != "fixture":
            continue
        autouse = any(
            kw.arg == "autouse" and isinstance(kw.value, ast.Constant) and kw.value.value is True
            for kw in dec.keywords
        )
        scope = next(
            (kw.value.value for kw in dec.keywords
             if kw.arg == "scope" and isinstance(kw.value, ast.Constant)),
            "function",
        )
        if autouse and scope == "function":
            return True
    return False


def find_per_test_mktemp_calls(source: str) -> List[Tuple[str, int]]:
    """``(fixture_name, lineno)`` of each ``.mktemp(...)`` in a per-test autouse fixture."""
    found: List[Tuple[str, int]] = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        if not _is_function_scoped_autouse(fn):
            continue
        for node in ast.walk(fn):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr == "mktemp"
            ):
                found.append((fn.name, node.lineno))
    return found


@pytest.mark.parametrize("conftest", _CONFTESTS, ids=lambda p: p.relative_to(_REPO_ROOT).as_posix())
def test_no_function_scoped_autouse_fixture_calls_mktemp(conftest: Path) -> None:
    found = find_per_test_mktemp_calls(conftest.read_text(encoding="utf-8"))
    assert not found, (
        "per-test autouse fixtures call tmp_path_factory.mktemp (an O(entries-in-basetemp) scan per call, "
        f"quadratic over a worker): {found}. Use conftest.py::_fresh_per_test_dir instead."
    )


def test_detector_flags_a_per_test_mktemp_and_ignores_session_scope() -> None:
    """Self-test: the detector is not vacuous."""
    per_test = (
        "import pytest\n"
        "@pytest.fixture(autouse=True)\n"
        "def _f(tmp_path_factory):\n"
        "    tmp_path_factory.mktemp('x')\n"
    )
    assert find_per_test_mktemp_calls(per_test) == [("_f", 4)]
    session = per_test.replace("autouse=True", "scope='session', autouse=True")
    assert find_per_test_mktemp_calls(session) == []
    opt_in = per_test.replace("autouse=True", "")
    assert find_per_test_mktemp_calls(opt_in) == []


def test_per_test_dirs_are_fresh_empty_and_under_basetemp(tmp_path_factory: pytest.TempPathFactory) -> None:
    import data.robinhood_login as rhl
    import runtime_flags
    from conftest import _fresh_per_test_dir

    base = tmp_path_factory.getbasetemp().resolve()
    store_dir = Path(os.environ[runtime_flags.PATH_OVERRIDE_ENV_VAR]).parent
    lock_dir = Path(rhl._lock_dir_override)
    extra = _fresh_per_test_dir(tmp_path_factory, "probe")

    dirs = [store_dir, lock_dir, extra]
    assert len({d.resolve() for d in dirs}) == 3, "each call must return its own directory"
    for d in dirs:
        assert d.is_dir(), d
        assert not any(d.iterdir()), f"{d} must start empty"
        assert base in d.resolve().parents, f"{d} must live under pytest's base temp dir {base}"
        assert d.parent.name == "per_test_dirs", d
        assert oct(d.stat().st_mode & 0o777) == oct(0o700), f"{d} must be private like mktemp's"
    assert store_dir.name.startswith("runtime_flags_")
    assert lock_dir.name.startswith("rh_login_lock_")


def test_per_test_dirs_differ_between_calls_in_one_test(tmp_path_factory: pytest.TempPathFactory) -> None:
    from conftest import _fresh_per_test_dir

    first = _fresh_per_test_dir(tmp_path_factory, "same_label")
    second = _fresh_per_test_dir(tmp_path_factory, "same_label")
    assert first != second
    assert first.parent == second.parent
