"""FMP daily-bar history goes through ONE store (plan
``.claude/fmp_bar_store_implementation_plan.md`` section 6, PR 2b).

1. No production module outside the allowlist touches FMP's EOD endpoint:
   no attribute, import, bare name or ``getattr`` use of ``historical_eod`` /
   ``historical_eod_full_range``, and no ``historical-price-eod`` path literal.
   ``data/market_data.py`` (the daemon's own bars, kept while PR 2c is deferred)
   is pinned to its three call sites. A stale allowlist entry fails too, and
   every pattern is self-tested.
2. ``data/fmp_client.py`` holds the only ``requests.get`` to FMP (the ledger
   and admission sit in ``_fmp_get``), and no other module names FMP's host.
3. Study code uses the offline store API: the job entry points (``ensure``,
   ``run_job``, ``load_frames``, ``import_pickles``) are called only from the
   job runners.

Walks the tree with ``tests/_repo_walk.py::iter_repo_files``.
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, List, Tuple

import pytest

from tests._repo_walk import REPO_ROOT, iter_repo_files

EOD_NAMES = frozenset({"historical_eod", "historical_eod_full_range"})
EOD_PATH = "historical-price-eod"

#: Modules allowed to reach FMP's EOD endpoint, with their pinned site counts
#: (None = any number).
EOD_ALLOWLIST: Dict[str, object] = {
    "data/fmp_client.py": None,          # the client itself
    "data/eod_bar_store.py": None,       # the one store for studies and bulk jobs
    "scripts/verify_fmp_bars.py": None,  # a gate that needs a fresh vendor answer
    "data/market_data.py": 3,            # the daemon's bars (PR 2c deferred): three sites
    # The usage ledger names the path only to classify metered rows for the EOD
    # runaway cap (``EOD_PATH_PREFIX``); it fetches nothing. Pinned at 0 calls.
    "data/fmp_usage.py": 0,
}

#: The store's job entry points, and the modules allowed to call them.
JOB_CALLS = frozenset({"ensure", "run_job", "load_frames", "import_pickles"})
JOB_RUNNERS = frozenset({
    "data/eod_bar_store.py",
    "scripts/lab_backtest.py",
    "scripts/lab_sleeve_build.py",
    "scripts/lab_scheduler.py",
    "scripts/refresh_validations.py",
    "ml/forecast_backfill.py",
    # FMP PR 4: the monthly trainers' panels (meta-labelers ten years, the
    # LGBM ranker 504 bars per ticker).
    "scripts/train_meta_labelers.py",
    "scripts/train_lgbm.py",
    # The SEC filings backfill prices each filing at the as-traded close (2026-12-28).
    "scripts/backfill_edgar_fundamentals.py",
})

FMP_HOST = "financialmodelingprep.com"
#: settings.py carries the base-URL default and a description link.
HOST_ALLOWLIST = frozenset({"data/fmp_client.py", "settings.py"})


def _production_files() -> List[Path]:
    out = []
    for path in iter_repo_files("*.py"):
        rel = path.relative_to(REPO_ROOT)
        top = rel.parts[0]
        if top in {"tests", "legacy", ".claude", ".agents", ".gemini", "node_modules", "webapp"}:
            continue
        if top.startswith(".") or rel.name.startswith("test_"):
            continue
        out.append(path)
    return out


def _docstring_nodes(tree: ast.AST) -> set:
    ids = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            body = getattr(node, "body", [])
            if body and isinstance(body[0], ast.Expr) and isinstance(body[0].value, ast.Constant) \
                    and isinstance(body[0].value.value, str):
                ids.add(id(body[0].value))
    return ids


def eod_sites(source: str) -> List[Tuple[int, str]]:
    """Every EOD reference in ``source``: (line, kind)."""
    tree = ast.parse(source)
    docs = _docstring_nodes(tree)
    hits: List[Tuple[int, str]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr in EOD_NAMES:
            hits.append((node.lineno, f"attribute .{node.attr}"))
        elif isinstance(node, ast.Name) and node.id in EOD_NAMES:
            hits.append((node.lineno, f"name {node.id}"))
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            for alias in node.names:
                if alias.name.rsplit(".", 1)[-1] in EOD_NAMES:
                    hits.append((node.lineno, f"import {alias.name}"))
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in {
                "getattr", "hasattr", "setattr"} and len(node.args) >= 2 and isinstance(node.args[1], ast.Constant) \
                and node.args[1].value in EOD_NAMES:
            hits.append((node.lineno, f"{node.func.id}(..., {node.args[1].value!r})"))
        elif isinstance(node, ast.Constant) and isinstance(node.value, str) and id(node) not in docs:
            v = node.value.lstrip("/")
            if v.startswith(EOD_PATH) or f"/{EOD_PATH}" in node.value and "/stable/" in node.value:
                hits.append((node.lineno, f"path literal {node.value[:40]!r}"))
    return hits


def job_calls(source: str) -> List[Tuple[int, str]]:
    """Calls of the store's job entry points, in a module that imports the store."""
    tree = ast.parse(source)
    imports_store = any(
        (isinstance(n, ast.ImportFrom) and (n.module == "data.eod_bar_store"
                                            or (n.module == "data" and any(a.name == "eod_bar_store"
                                                                           for a in n.names))))
        or (isinstance(n, ast.Import) and any(a.name == "data.eod_bar_store" for a in n.names))
        for n in ast.walk(tree)
    )
    if not imports_store:
        return []
    out = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            f = node.func
            name = f.attr if isinstance(f, ast.Attribute) else f.id if isinstance(f, ast.Name) else None
            if name in JOB_CALLS:
                out.append((node.lineno, name))
    return out


# -- self-tests of every pattern ----------------------------------------------

@pytest.mark.parametrize("src,kind", [
    ("from data import fmp_client\nfmp_client.historical_eod('X', variant='full')", "attribute"),
    ("fmp_client.historical_eod_full_range('X', variant='full', from_date='a', to_date='b')", "attribute"),
    ("from data.fmp_client import historical_eod_full_range", "import"),
    ("from data.fmp_client import historical_eod as h\nh('X')", "import"),
    ("f = historical_eod", "name"),
    ("getattr(fmp_client, 'historical_eod')('X')", "getattr"),
    ("p = f'historical-price-eod/{v}'", "path literal"),
    ("p = '/historical-price-eod/full'", "path literal"),
    ("u = 'https://financialmodelingprep.com/stable/historical-price-eod/full'", "path literal"),
])
def test_each_pattern_is_detected(src, kind):
    hits = eod_sites(src)
    assert hits and any(k.startswith(kind) for _, k in hits), hits


def test_prose_and_docstrings_are_not_flagged():
    src = '"""Uses historical_eod and /historical-price-eod (docs)."""\nx = "the historical-price-eod variant"\n'
    assert eod_sites(src) == []


def test_job_call_detector():
    src = "from data import eod_bar_store\neod_bar_store.load_frames('n', [], 'v', 'a', 'b')\n"
    assert job_calls(src) == [(2, "load_frames")]
    assert job_calls("x.ensure(1)\n") == []  # a module that never imports the store


# -- the guards ---------------------------------------------------------------

@pytest.mark.repo_guard
def test_no_module_outside_the_allowlist_touches_fmp_eod():
    found: Dict[str, List[Tuple[int, str]]] = {}
    for path in _production_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        hits = eod_sites(path.read_text(encoding="utf-8"))
        if hits:
            found[rel] = hits
    offenders = {f: h for f, h in found.items() if f not in EOD_ALLOWLIST}
    assert not offenders, (
        "FMP daily-bar history goes only through data/eod_bar_store.py inside an admitted job "
        f"(CLAUDE.md, plan section 6). Offenders: {offenders}")
    for rel, pinned in EOD_ALLOWLIST.items():
        assert rel in found, f"stale allowlist entry: {rel} no longer touches FMP EOD"
        if pinned is not None:
            calls = [k for _, k in found[rel] if k.startswith("attribute")]
            assert len(calls) == pinned, f"{rel}: {len(calls)} EOD call sites, pinned at {pinned}: {found[rel]}"


@pytest.mark.repo_guard
def test_fmp_client_holds_the_only_requests_get_to_fmp():
    src = (REPO_ROOT / "data" / "fmp_client.py").read_text(encoding="utf-8")
    tree = ast.parse(src)
    gets = [n for n in ast.walk(tree) if isinstance(n, ast.Call) and isinstance(n.func, ast.Attribute)
            and n.func.attr == "get" and isinstance(n.func.value, ast.Name) and n.func.value.id == "requests"]
    # Since 2026-12-04 the one literal ``requests.get`` is the test-compat path of ``_http_get``
    # (the keep-alive Session path uses ``session.get``); ``_fmp_get`` is its only caller.
    assert len(gets) == 1, f"data/fmp_client.py must have exactly one requests.get (in _http_get): {len(gets)}"
    enclosing = [f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
                 and any(g is n for n in ast.walk(f) for g in gets)]
    assert enclosing == ["_http_get"]
    callers = [f.name for f in ast.walk(tree) if isinstance(f, ast.FunctionDef)
               and any(isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "_http_get"
                       for n in ast.walk(f))]
    assert callers == ["_fmp_get"]
    for path in _production_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in HOST_ALLOWLIST:
            continue
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            if isinstance(node, ast.Constant) and isinstance(node.value, str) and FMP_HOST in node.value:
                if node.value.lstrip().startswith(("http", FMP_HOST)):
                    pytest.fail(f"{rel}:{node.lineno} names FMP's host outside data/fmp_client.py")


@pytest.mark.repo_guard
def test_studies_use_only_the_offline_store_api():
    offenders = {}
    for path in _production_files():
        rel = path.relative_to(REPO_ROOT).as_posix()
        if rel in JOB_RUNNERS:
            continue
        calls = job_calls(path.read_text(encoding="utf-8"))
        if calls:
            offenders[rel] = calls
    assert not offenders, (
        "Only the job runners may run the bar store's admitted jobs; study code reads with "
        f"read()/read_wide() (plan section 6): {offenders}")
    for rel in JOB_RUNNERS:
        assert (REPO_ROOT / rel).exists(), f"stale job-runner entry: {rel}"
