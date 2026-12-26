"""The root conftest must cap native thread pools before any heavy import.

``conftest.py`` does ``os.environ.setdefault(v, "1")`` for the OpenMP / BLAS
thread-count variables and joblib's ``LOKY_MAX_CPU_COUNT`` near its top. numpy / scipy / LightGBM / torch read them
once, at load, so the caps only work if they are set BEFORE the first such
import; under pytest-xdist each worker otherwise starts one thread per core and
N workers on N cores oversubscribe it N-fold (measured 2026-11-24: the offline
suite stalled uncapped, finished in 7m26s capped). ``setdefault`` means an
operator who deliberately exports another value keeps it.

Two layers:

* a static AST guard (no subprocess) pins the ORDER -- the loop sits ahead of
  every top-level numpy / pandas / ... / repo-package import in ``conftest.py``;
* one subprocess runs the real ``conftest.py`` and checks the values it leaves in
  ``os.environ``, both with the variables unset and with one pre-exported.
"""
import ast
import json
import os
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CONFTEST = _REPO_ROOT / "conftest.py"

_THREAD_CAP_VARS = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_THREAD_LIMIT",
                    "LOKY_MAX_CPU_COUNT")

# Third-party packages that read the thread-count variables when first imported.
_HEAVY_THIRD_PARTY = frozenset({
    "numpy", "pandas", "scipy", "sklearn", "lightgbm", "xgboost",
    "torch", "tensorflow", "statsmodels", "numba",
})


def _import_time_nodes(body):
    """Every statement that runs when the module is imported, in source order.

    Descends into ``if`` / ``try`` / ``for`` / ``with`` / class bodies but not
    into function bodies, which only run when called (so an import or a
    ``setdefault`` inside a function does not count).
    """
    for node in body:
        yield node
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for field in ("body", "orelse", "finalbody"):
            yield from _import_time_nodes(getattr(node, field, None) or [])
        for handler in getattr(node, "handlers", None) or []:
            yield from _import_time_nodes(handler.body)


def _is_environ_setdefault(call: ast.Call) -> bool:
    return (
        isinstance(call.func, ast.Attribute)
        and call.func.attr == "setdefault"
        and ast.unparse(call.func.value) == "os.environ"
    )


def _is_repo_module(top_level_name: str) -> bool:
    return top_level_name not in sys.stdlib_module_names and (
        (_REPO_ROOT / top_level_name).is_dir() or (_REPO_ROOT / f"{top_level_name}.py").is_file()
    )


def _thread_cap_layout(source: str):
    """Return ``(cap_lines, heavy_imports)`` for a module's source text.

    ``cap_lines`` maps each variable name set through ``os.environ.setdefault``
    at import time to the first line of the statement that sets it (the ``for``
    line when it is set in a loop over a literal tuple of names).
    ``heavy_imports`` is a list of ``(lineno, module)`` for every import-time
    import of a heavy third-party package or of a repo package.
    """
    nodes = list(_import_time_nodes(ast.parse(source).body))

    cap_lines: dict = {}
    heavy_imports = []
    for node in nodes:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Call) and _is_environ_setdefault(node.value):
            args = node.value.args
            if args and isinstance(args[0], ast.Constant) and isinstance(args[0].value, str):
                cap_lines.setdefault(args[0].value, node.lineno)
        elif (
            isinstance(node, ast.For)
            and isinstance(node.target, ast.Name)
            and isinstance(node.iter, (ast.Tuple, ast.List, ast.Set))
        ):
            sets_loop_var = any(
                isinstance(call, ast.Call)
                and _is_environ_setdefault(call)
                and call.args
                and isinstance(call.args[0], ast.Name)
                and call.args[0].id == node.target.id
                for stmt in node.body
                for call in ast.walk(stmt)
            )
            if sets_loop_var:
                for elt in node.iter.elts:
                    if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                        cap_lines.setdefault(elt.value, node.lineno)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                heavy_imports.append((node.lineno, alias.name))
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            heavy_imports.append((node.lineno, node.module))

    heavy_imports = [
        (lineno, module) for lineno, module in heavy_imports
        if module.split(".")[0] in _HEAVY_THIRD_PARTY or _is_repo_module(module.split(".")[0])
    ]
    return cap_lines, sorted(heavy_imports)


def _ordering_violations(source: str) -> list:
    """Human-readable problems with the thread-cap loop in ``source`` (empty = fine)."""
    cap_lines, heavy_imports = _thread_cap_layout(source)
    problems = [f"{v} is not set through os.environ.setdefault at import time"
                for v in _THREAD_CAP_VARS if v not in cap_lines]
    if problems:
        return problems
    if not heavy_imports:
        return ["no heavy / repo import found: the ordering check would be vacuous"]
    last_cap_line = max(cap_lines[v] for v in _THREAD_CAP_VARS)
    first_line, first_module = heavy_imports[0]
    if last_cap_line >= first_line:
        return [f"thread caps are set at line {last_cap_line}, not before the first heavy import "
                f"({first_module!r} at line {first_line})"]
    return []


# -- static guard on the real conftest -----------------------------------------------

def test_conftest_sets_thread_caps_before_any_heavy_import():
    problems = _ordering_violations(_CONFTEST.read_text(encoding="utf-8"))
    assert not problems, "; ".join(problems)


# -- the guard itself is not vacuous --------------------------------------------------

_GOOD = '''
import os
import sys
for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_THREAD_LIMIT",
                    "LOKY_MAX_CPU_COUNT"):
    os.environ.setdefault(_v, "1")
import numpy as np
'''


def test_guard_accepts_loop_ahead_of_heavy_import():
    assert _ordering_violations(_GOOD) == []


def test_guard_flags_heavy_import_ahead_of_loop_and_ignores_function_scope():
    heavy_first = _GOOD.replace("import sys\n", "import sys\nimport pandas as pd\n")
    assert any("pandas" in p for p in _ordering_violations(heavy_first))

    # A repo package counts as heavy too (settings builds the pydantic singleton).
    repo_first = _GOOD.replace("import sys\n", "import sys\nfrom settings import settings\n")
    assert any("settings" in p for p in _ordering_violations(repo_first))

    # An import that only runs when a function is called does not count...
    in_function = _GOOD.replace(
        "import numpy as np\n", "def _later():\n    import numpy as np\n    return np\n")
    assert _ordering_violations(in_function) == ["no heavy / repo import found: "
                                                 "the ordering check would be vacuous"]

    # ...and neither does a setdefault hidden inside a function.
    hidden = '''
import os
def _cap():
    for _v in ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS", "OMP_THREAD_LIMIT",
                    "LOKY_MAX_CPU_COUNT"):
        os.environ.setdefault(_v, "1")
import numpy as np
'''
    assert len(_ordering_violations(hidden)) == len(_THREAD_CAP_VARS)


def test_guard_flags_a_missing_variable():
    missing = _GOOD.replace('"OMP_THREAD_LIMIT"', '"SOMETHING_ELSE"')
    assert _ordering_violations(missing) == ["OMP_THREAD_LIMIT is not set through "
                                             "os.environ.setdefault at import time"]


# -- behavioral: run the real conftest in a child process ----------------------------

# Runs conftest.py twice in one fresh interpreter: once with all the variables
# absent, once with only OMP_NUM_THREADS pre-exported as "2" (an operator override).
# runpy re-executes the file each time, so each run sees the environment as set up here.
_CHILD = """
import json, os, runpy, sys

conftest, names = sys.argv[1], sys.argv[2:]
assert not [n for n in names if n in os.environ], "child must start with the caps unset"

runpy.run_path(conftest)
unset = {n: os.environ.get(n) for n in names}

for n in names:
    os.environ.pop(n, None)
os.environ["OMP_NUM_THREADS"] = "2"
runpy.run_path(conftest)
operator = {n: os.environ.get(n) for n in names}

print(json.dumps({"unset": unset, "operator": operator}))
"""


def test_conftest_caps_threads_at_one_but_respects_an_operator_value(tmp_path):
    """Unset -> every variable is "1"; a pre-exported OMP_NUM_THREADS=2 stays "2"
    while the others are still capped."""
    env = {k: v for k, v in os.environ.items() if k not in _THREAD_CAP_VARS}
    env["TMPDIR"] = str(tmp_path)  # the conftest's temp dirs land here, cleaned with tmp_path
    out = subprocess.run(
        [sys.executable, "-I", "-c", _CHILD, str(_CONFTEST), *_THREAD_CAP_VARS],
        cwd=_REPO_ROOT, env=env, capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr
    seen = json.loads(out.stdout.strip().splitlines()[-1])

    assert seen["unset"] == {name: "1" for name in _THREAD_CAP_VARS}
    assert seen["operator"] == {
        "OMP_NUM_THREADS": "2",
        "OPENBLAS_NUM_THREADS": "1",
        "MKL_NUM_THREADS": "1",
        "OMP_THREAD_LIMIT": "1",
        "LOKY_MAX_CPU_COUNT": "1",
    }
