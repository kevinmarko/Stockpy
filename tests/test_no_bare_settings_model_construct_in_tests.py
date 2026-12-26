"""
tests/test_no_bare_settings_model_construct_in_tests.py
=======================================================
AST guard: no test calls ``Settings.model_construct()`` without its own
``LOCAL_DATA_ROOT``.

Why: the root ``conftest.py`` keeps the suite out of the operator's real data
root by setting ``LOCAL_DATA_ROOT`` (and ``OUTPUT_DIR``) as environment
variables before any import. ``Settings()`` reads them, but
``Settings.model_construct()`` skips the environment entirely, so its
``LOCAL_DATA_ROOT`` is the field default, the real ``~/.stockpy_local``. Any
model validation on that instance (``validate_assignment`` re-runs
``Settings._derive_local_data_root_paths``) then ``mkdir``s the real root and
its ``output/`` on the machine running the tests. That happened: an empty
``~/.stockpy_local/output`` appeared after every full offline run, traced
(2026-11-25) to ``test_paper_pipeline_regime_skip.py``'s off-values test.

Use ``settings.model_copy()`` (a copy of the redirected singleton) to validate
a value, or pass ``LOCAL_DATA_ROOT=`` explicitly when a bare instance is really
needed. The runtime backstop for every other way in is the session-finish
check in the root ``conftest.py`` (``_real_local_data_root_*``).
"""
from __future__ import annotations

import ast
from pathlib import Path

import pytest

TESTS_DIR = Path(__file__).resolve().parent


def _bare_model_construct_calls(source: str, filename: str = "<src>") -> list[int]:
    """Line numbers of ``Settings.model_construct(...)`` calls that pass no
    ``LOCAL_DATA_ROOT`` keyword."""
    lines = []
    for node in ast.walk(ast.parse(source, filename=filename)):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "model_construct"):
            continue
        owner = func.value
        owner_name = owner.id if isinstance(owner, ast.Name) else getattr(owner, "attr", None)
        if owner_name != "Settings":
            continue
        if any(kw.arg == "LOCAL_DATA_ROOT" for kw in node.keywords):
            continue
        lines.append(node.lineno)
    return lines


def test_guard_flags_the_pattern_that_leaked():
    # The exact shape that created ~/.stockpy_local/output, and the module-
    # qualified spelling; a call with its own LOCAL_DATA_ROOT is allowed.
    leaked = (
        "from settings import Settings\n"
        "s = Settings.model_construct()\n"
        "import settings as m\n"
        "t = m.Settings.model_construct(OUTPUT_DIR='x')\n"
        "ok = Settings.model_construct(LOCAL_DATA_ROOT='/tmp/x')\n"
    )
    assert _bare_model_construct_calls(leaked) == [2, 4]


@pytest.mark.repo_guard
def test_no_test_builds_a_bare_settings_model_construct():
    offenders = []
    for path in sorted(TESTS_DIR.rglob("*.py")):
        for line in _bare_model_construct_calls(path.read_text(encoding="utf-8"), str(path)):
            offenders.append(f"{path.relative_to(TESTS_DIR.parent)}:{line}")
    assert not offenders, (
        "Settings.model_construct() without LOCAL_DATA_ROOT skips conftest's env redirect "
        "and creates the real ~/.stockpy_local when validated; use settings.model_copy(): "
        + ", ".join(offenders)
    )
