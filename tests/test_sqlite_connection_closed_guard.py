"""AST guard: tests never open SQLite as ``with sqlite3.connect(...) as conn:``.

``sqlite3.Connection.__exit__`` commits or rolls back; it does NOT close the
connection. In CPython 3.12 the dropped connection often sits in a reference
cycle, so its file handles (the database and its ``-wal`` file) stay open until
the cycle collector runs. A helper that inserted one row per connection left 41
handles open per test; across one long xdist worker that crossed the Mac's
launchd soft limit of 256 open files, and the nightly failed with
``sqlite3.OperationalError: unable to open database file``
(``docs/known_issues/nightly_sqlite_fd_leak_2026_12.md``).

Write ``with closing(sqlite3.connect(...)) as conn, conn:`` instead: it closes
the connection and still commits/rolls back. A plain ``conn = sqlite3.connect``
closed in ``finally`` is fine too and is not flagged.
"""
from __future__ import annotations

import ast
from pathlib import Path

from tests._repo_walk import REPO_ROOT, iter_repo_files

import pytest

_SELF = Path(__file__).resolve()


def _is_sqlite_connect(node: ast.AST) -> bool:
    return (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "connect"
        and isinstance(node.func.value, ast.Name)
        and node.func.value.id == "sqlite3"
    )


def _offenders(source: str) -> list[int]:
    out = []
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, (ast.With, ast.AsyncWith)):
            for item in node.items:
                if _is_sqlite_connect(item.context_expr):
                    out.append(node.lineno)
    return out


def test_guard_detects_the_bare_form_and_accepts_closing():
    assert _offenders("import sqlite3\nwith sqlite3.connect('x') as c:\n    pass\n") == [2]
    ok = (
        "import sqlite3\nfrom contextlib import closing\n"
        "with closing(sqlite3.connect('x')) as c, c:\n    pass\n"
    )
    assert _offenders(ok) == []


@pytest.mark.repo_guard
def test_no_test_opens_sqlite_with_a_bare_with_block():
    bad = []
    for path in iter_repo_files("*.py", REPO_ROOT / "tests"):
        if path.resolve() == _SELF:
            continue
        for line in _offenders(path.read_text(encoding="utf-8")):
            bad.append(f"{path.relative_to(REPO_ROOT)}:{line}")
    assert not bad, (
        "`with sqlite3.connect(...)` does not close the connection; use "
        "`with closing(sqlite3.connect(...)) as conn, conn:` instead:\n  " + "\n  ".join(bad)
    )
