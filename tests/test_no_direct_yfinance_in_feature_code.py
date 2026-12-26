"""
tests/test_no_direct_yfinance_in_feature_code.py
=================================================
AST guard for CLAUDE.md's data-access rule: feature code never calls yfinance
directly. Quotes, bars, fundamentals and dividends go through
``data.market_data.get_provider()`` (``CompositeProvider``: FMP first,
yfinance only as its logged fallback); pipeline fetches go through
``data_engine.py``'s ``IDataProvider`` implementations, which themselves read
through that provider.

Until 2026-11 five feature paths bypassed the provider (``DataEngine
.fetch_fundamentals_raw``'s per-ticker ``yf.Ticker(s).dividends``,
``DataEngine.fetch_technical_raw``, ``allocators/dual_momentum.py``,
``research_engine.fetch_returns_for_clustering`` and ``validation/harness.py``'s
SPY downloads), so the platform hit Yahoo every cycle even with FMP primary,
and Yahoo rate-limited it.

The guard flags, in every non-test, non-``legacy/``, non-``scripts/`` module:

* an attribute access ``<alias>.Ticker`` / ``<alias>.download`` where
  ``<alias>`` is a name the module bound to the ``yfinance`` package
  (``import yfinance as yf``, ``import yfinance``), and
* ``from yfinance import Ticker`` / ``download``.

Each hit must be in :data:`ALLOWED`, keyed by file and the enclosing
``Class.method`` / function (``"*"`` = whole file), with the reason.
"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Dict, List, Set, Tuple
from tests._repo_walk import iter_repo_files

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

# Directory names never scanned: tests and test infra, archived code, one-off
# operator scripts (CLAUDE.md scope), vendored / generated trees.
_EXCLUDED_DIRS = {
    "tests", "legacy", "scripts", ".venv", "venv", "node_modules", "webapp",
    ".git", ".claude", ".agents", "__pycache__", "build", "dist", "site-packages",
    "mcp_widgets",
}
_FLAGGED_ATTRS = {"Ticker", "download"}

# (relative path, enclosing qualname or "*") -> reason
ALLOWED: Dict[Tuple[str, str], str] = {
    ("data/market_data.py", "*"): (
        "The sanctioned provider module: YFinanceProvider (the FMP chain's "
        "fallback), YahooFundamentalsProvider (non-FMP fundamentals config) "
        "and YFinanceOptionsProvider (FMP has no options chains)."
    ),
    ("data_engine.py", "DataEngine.fetch_options_chain"): (
        "Option chains: FMP has no options-chain endpoint, so yfinance is the "
        "only source (data_engine.fetch_options_chain / YFinanceOptionsProvider)."
    ),
}


def _iter_feature_modules() -> List[Path]:
    out: List[Path] = []
    for path in iter_repo_files("*.py"):
        rel_parts = path.relative_to(REPO_ROOT).parts
        if any(part in _EXCLUDED_DIRS for part in rel_parts[:-1]):
            continue
        if path.name == "conftest.py" or path.name.startswith("test_"):
            continue
        out.append(path)
    return sorted(out)


def _yfinance_aliases(tree: ast.AST) -> Set[str]:
    aliases: Set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "yfinance":
                    aliases.add(alias.asname or "yfinance")
    return aliases


class _Finder(ast.NodeVisitor):
    def __init__(self, aliases: Set[str]) -> None:
        self.aliases = aliases
        self.stack: List[str] = []
        self.hits: List[Tuple[str, int, str]] = []  # (qualname, lineno, text)

    def _scoped(self, node: ast.AST, name: str) -> None:
        self.stack.append(name)
        self.generic_visit(node)
        self.stack.pop()

    def visit_ClassDef(self, node: ast.ClassDef) -> None:
        self._scoped(node, node.name)

    def visit_FunctionDef(self, node: ast.FunctionDef) -> None:
        self._scoped(node, node.name)

    def visit_AsyncFunctionDef(self, node: ast.AsyncFunctionDef) -> None:
        self._scoped(node, node.name)

    def _qualname(self) -> str:
        return ".".join(self.stack) or "<module>"

    def visit_Attribute(self, node: ast.Attribute) -> None:
        if (
            node.attr in _FLAGGED_ATTRS
            and isinstance(node.value, ast.Name)
            and node.value.id in self.aliases
        ):
            self.hits.append((self._qualname(), node.lineno, f"{node.value.id}.{node.attr}"))
        self.generic_visit(node)

    def visit_ImportFrom(self, node: ast.ImportFrom) -> None:
        if node.module == "yfinance":
            for alias in node.names:
                if alias.name in _FLAGGED_ATTRS:
                    self.hits.append(
                        (self._qualname(), node.lineno, f"from yfinance import {alias.name}")
                    )
        self.generic_visit(node)


def _scan() -> List[Tuple[str, str, int, str]]:
    found: List[Tuple[str, str, int, str]] = []
    for path in _iter_feature_modules():
        try:
            source = path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(path))
        except (SyntaxError, UnicodeDecodeError):
            continue
        aliases = _yfinance_aliases(tree)
        finder = _Finder(aliases)
        finder.visit(tree)
        rel = path.relative_to(REPO_ROOT).as_posix()
        for qualname, lineno, text in finder.hits:
            found.append((rel, qualname, lineno, text))
    return found


def _is_allowed(rel: str, qualname: str) -> bool:
    return (rel, "*") in ALLOWED or (rel, qualname) in ALLOWED


@pytest.mark.repo_guard
def test_no_direct_yfinance_calls_outside_the_provider_layer():
    violations = [
        f"{rel}:{lineno} in {qualname}: {text}"
        for rel, qualname, lineno, text in _scan()
        if not _is_allowed(rel, qualname)
    ]
    assert not violations, (
        "Direct yfinance Ticker/download calls in feature code. Route them "
        "through data.market_data.get_provider() (get_intraday_bars, "
        "get_daily_bars_between, get_fundamentals, get_dividends), or add an "
        "ALLOWED entry with a reason if yfinance is genuinely the only source:\n"
        + "\n".join(violations)
    )


@pytest.mark.repo_guard
def test_every_allowlist_entry_is_still_used():
    """A stale allowlist entry would silently permit a future regression."""
    hits = {(rel, qualname) for rel, qualname, _lineno, _text in _scan()}
    hit_files = {rel for rel, _q in hits}
    stale = [
        key for key in ALLOWED
        if (key[1] == "*" and key[0] not in hit_files)
        or (key[1] != "*" and key not in hits)
    ]
    assert not stale, f"Allowlist entries with no matching call any more: {stale}"


def test_every_allowlist_entry_has_a_reason():
    for key, reason in ALLOWED.items():
        assert isinstance(reason, str) and len(reason.strip()) > 20, key


def test_guard_detects_aliased_and_from_imports():
    """The detector itself: an aliased attribute call and a from-import are
    both flagged, a string mentioning yf.Ticker is not."""
    tree = ast.parse(
        "import yfinance as yq\n"
        "from yfinance import download\n"
        "class A:\n"
        "    def f(self):\n"
        "        return yq.Ticker('X')\n"
        "def g():\n"
        "    return 'yf.Ticker in a string'\n"
    )
    finder = _Finder(_yfinance_aliases(tree))
    finder.visit(tree)
    texts = sorted((q, t) for q, _l, t in finder.hits)
    assert texts == [("<module>", "from yfinance import download"), ("A.f", "yq.Ticker")]


@pytest.mark.repo_guard
def test_previously_bypassing_modules_are_scanned_and_clean():
    """The five former bypass sites are in scope of the scan (not excluded by
    a directory rule) and no longer reference yfinance Ticker/download."""
    scanned = {p.relative_to(REPO_ROOT).as_posix() for p in _iter_feature_modules()}
    for rel in (
        "data_engine.py",
        "allocators/dual_momentum.py",
        "research_engine.py",
        "validation/harness.py",
    ):
        assert rel in scanned, rel
    hits = [(rel, q) for rel, q, _l, _t in _scan()]
    assert ("allocators/dual_momentum.py") not in {rel for rel, _q in hits}
    assert ("research_engine.py") not in {rel for rel, _q in hits}
    assert ("validation/harness.py") not in {rel for rel, _q in hits}
    assert {q for rel, q in hits if rel == "data_engine.py"} == {"DataEngine.fetch_options_chain"}
