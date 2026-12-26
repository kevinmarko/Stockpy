"""Module-global caches must not carry one test's data into the next.

Production modules cache into module globals (``global _X``, ``functools.cache``,
module dicts). They live as long as the pytest worker. ``tests/_process_global_caches.py``
lists the ones a test can leave filled with a value derived from its own fixtures,
and the root ``conftest.py`` autouse fixture ``_restore_process_global_caches_after_each_test``
restores them after every test. Three guards here:

1. ``test_restore_undoes_a_change_to_every_registered_cache`` - the snapshot/restore
   helper really undoes a change to each registered cache.
2. ``TestAutouseFixtureIsWired`` - a test that fills the caches through the real
   production code paths, then the next test on the same worker sees them clean.
   This is what fails if the conftest fixture is removed or stops running.
3. ``test_every_module_global_cache_is_classified`` - an AST inventory of production
   code. A new module-global cache must be added to ``RESETTABLE`` or given a reason in
   ``CLASSIFIED_BENIGN``, so a new leak cannot arrive unreviewed.

Evidence: ``docs/known_issues/module_global_cache_registry_followup_2026_11.md``; the six caches
PR #1310 reset are pinned by ``tests/test_module_global_cache_isolation.py``.
"""

from __future__ import annotations

import ast
import functools
import importlib
from pathlib import Path
from typing import Dict, Set
from unittest.mock import MagicMock

import pytest

from tests._process_global_caches import (
    CLASSIFIED_BENIGN,
    RESETTABLE,
    RESETTABLE_NAMES,
    restore,
    snapshot,
)
from tests._repo_walk import iter_repo_files

# The pair in TestAutouseFixtureIsWired must run in order on one worker.
pytestmark = pytest.mark.xdist_group(name="process_global_cache_isolation")

REPO_ROOT = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 1. snapshot/restore undoes a change to each registered cache
# ---------------------------------------------------------------------------


class _Marker:
    """A stand-in for 'a value some test built'."""


@pytest.mark.parametrize("cache", RESETTABLE, ids=lambda c: c.name)
def test_restore_undoes_a_change_to_every_registered_cache(cache, monkeypatch):
    module = importlib.import_module(cache.module)
    assert hasattr(module, cache.attr), f"{cache.name} no longer exists; update tests/_process_global_caches.py"
    snap = snapshot()
    current = getattr(module, cache.attr)

    if cache.kind == "container":
        before = dict(current) if isinstance(current, dict) else set(current)
        if isinstance(current, dict):
            current["__guard_probe__"] = _Marker()
        else:
            current.add("__guard_probe__")
        changed = restore(snap)
        assert getattr(module, cache.attr) is current, "a container is restored in place, not rebound"
        assert (dict(current) if isinstance(current, dict) else set(current)) == before
    elif cache.kind == "lru":
        import db_config

        monkeypatch.setattr(db_config, "create_readonly_db_engine", lambda url: _Marker())
        size_before = current.cache_info().currsize
        current("guard://probe-url")
        assert current.cache_info().currsize == size_before + 1
        changed = restore(snap)
        assert current.cache_info().currsize == size_before
    else:
        sentinel = MagicMock(name="leaked-by-a-test")
        monkeypatch.setattr(module, cache.attr, current)  # pytest puts the real value back last
        setattr(module, cache.attr, sentinel)
        changed = restore(snap)
        restored = getattr(module, cache.attr)
        assert restored is not sentinel
        assert restored is current or restored == current

    assert cache.name in changed


def test_a_cache_left_as_found_is_not_reported_changed():
    assert restore(snapshot()) == []


def test_a_module_imported_during_the_test_goes_back_to_its_pristine_value(monkeypatch):
    """A cache whose module was not imported at setup has no recorded value; restore
    returns it to the never-populated value from the table."""
    import data.market_data as market_data

    monkeypatch.setattr(market_data, "_default_provider", None)
    snap = snapshot()
    snap.pop("data.market_data:_default_provider")  # as if the module had not been imported at setup
    market_data._default_provider = MagicMock(name="provider-built-by-a-test")
    assert "data.market_data:_default_provider" in restore(snap)
    assert market_data._default_provider is None


# ---------------------------------------------------------------------------
# 2. the conftest fixture is wired: leak, then a clean next test
# ---------------------------------------------------------------------------

_PAIR_RAN: Dict[str, bool] = {"leaker": False}


def _dirty_names() -> Set[str]:
    """Registered caches that are not in their never-populated state right now."""
    import sys

    dirty: Set[str] = set()
    for cache in RESETTABLE:
        module = sys.modules.get(cache.module)
        if module is None or not hasattr(module, cache.attr):
            continue
        value = getattr(module, cache.attr)
        if cache.kind == "container":
            if value:
                dirty.add(cache.name)
        elif cache.kind == "lru":
            if value.cache_info().currsize:
                dirty.add(cache.name)
        elif value != cache.pristine:
            dirty.add(cache.name)
    return dirty


class TestAutouseFixtureIsWired:
    """Run in definition order on one worker (module-level xdist_group)."""

    def test_a_leaves_caches_filled_through_the_real_code_paths(self, monkeypatch):
        import data.attention_sources as attention_sources
        import data.market_data as market_data
        import db_config
        import engine.portfolio_exposure as portfolio_exposure
        import investyo_mcp_server as srv
        import signals.news_catalyst as news_catalyst

        # investyo_mcp_server: an lru_cache holding a fake engine keyed by db_url.
        monkeypatch.setattr(db_config, "create_readonly_db_engine", lambda url: _Marker())
        srv._readonly_engine("guard://postgres/url")
        # signals.news_catalyst: the one-time FinBERT load, with the loader replaced by a fake.
        def _fake_load() -> None:
            news_catalyst._FINBERT_PIPELINE = MagicMock(name="finbert")

        monkeypatch.setattr(news_catalyst, "_load_finbert_locked", _fake_load)
        monkeypatch.setattr(news_catalyst, "_FINBERT_PIPELINE", None)
        monkeypatch.setattr(news_catalyst, "_FINBERT_LOAD_ATTEMPTED", False)
        news_catalyst._get_finbert_pipeline()
        # data.market_data / data.attention_sources: singletons built under this test's settings.
        market_data.get_provider()
        attention_sources.get_attention_source()
        # engine.portfolio_exposure: a sector map cached regardless of the csv_path asked for.
        portfolio_exposure._load_sector_map()

        assert _dirty_names() >= {
            "investyo_mcp_server:_readonly_engine",
            "signals.news_catalyst:_FINBERT_PIPELINE",
            "signals.news_catalyst:_FINBERT_LOAD_ATTEMPTED",
            "data.market_data:_default_provider",
            "data.attention_sources:_default_source",
            "engine.portfolio_exposure:_SECTOR_MAP_LOADED",
        }, "the leaking test did not fill the caches it is meant to fill"
        _PAIR_RAN["leaker"] = True

    def test_b_the_next_test_starts_with_those_caches_clean(self):
        if not _PAIR_RAN["leaker"]:
            # Run on its own (e.g. -k test_b): nothing was leaked, so only check the state.
            assert _dirty_names() == set()
            return
        import data.market_data as market_data

        assert market_data._default_provider is None
        assert _dirty_names() == set()


# ---------------------------------------------------------------------------
# 3. every module-global cache in production code is classified
# ---------------------------------------------------------------------------

_SKIP_DIRS = {"tests", "legacy", "webapp", "node_modules", ".venv", ".claude", ".git", "docs", "deploy", "__pycache__"}
_MUTATING_CALLS = {"append", "add", "update", "setdefault", "extend", "pop", "clear", "popitem"}
_CONTAINER_FACTORIES = {
    "dict", "list", "set", "OrderedDict", "defaultdict", "deque", "Counter",
    "WeakValueDictionary", "WeakKeyDictionary",
}


def _module_name(path: Path) -> str:
    return ".".join(path.relative_to(REPO_ROOT).with_suffix("").parts)


def _production_files():
    for path in iter_repo_files("*.py"):
        dir_parts = path.relative_to(REPO_ROOT).parts[:-1]
        if any(d in _SKIP_DIRS or d.startswith(".") for d in dir_parts):
            continue
        name = path.name
        if not name.startswith("test_") and name != "conftest.py":
            yield path


def _find_module_global_caches(tree: ast.Module, module: str) -> Set[str]:
    """``module:name`` for module-level state a function rebinds via ``global``, a
    module-level dict/list/set a function writes to, and functions wrapped in a
    functools cache decorator."""
    found: Set[str] = set()
    containers: Set[str] = set()
    for node in tree.body:
        targets, value = [], None
        if isinstance(node, ast.Assign):
            targets, value = [t for t in node.targets if isinstance(t, ast.Name)], node.value
        elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            targets, value = [node.target], node.value
        if value is None:
            continue
        is_container = isinstance(value, (ast.Dict, ast.List, ast.Set)) or (
            isinstance(value, ast.Call) and ast.unparse(value.func).split(".")[-1] in _CONTAINER_FACTORIES
        )
        if is_container:
            containers.update(t.id for t in targets)

    for fn in ast.walk(tree):
        if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
            continue
        for deco in fn.decorator_list:
            text = ast.unparse(deco)
            if "lru_cache" in text or text.endswith("cache") or "cached" in text:
                found.add(f"{module}:{fn.name}")
        declared_global: Set[str] = set()
        locally_bound: Set[str] = set()
        rebound: Set[str] = set()
        written: Set[str] = set()
        for stmt in ast.walk(fn):
            if isinstance(stmt, ast.Global):
                declared_global.update(stmt.names)
            if isinstance(stmt, (ast.Assign, ast.AugAssign, ast.AnnAssign)):
                stmt_targets = stmt.targets if isinstance(stmt, ast.Assign) else [stmt.target]
                for target in stmt_targets:
                    if isinstance(target, ast.Name):
                        rebound.add(target.id)
                        locally_bound.add(target.id)
                    elif isinstance(target, ast.Subscript) and isinstance(target.value, ast.Name):
                        written.add(target.value.id)
            elif (
                isinstance(stmt, ast.Call)
                and isinstance(stmt.func, ast.Attribute)
                and isinstance(stmt.func.value, ast.Name)
                and stmt.func.attr in _MUTATING_CALLS
            ):
                written.add(stmt.func.value.id)
        found.update(f"{module}:{n}" for n in declared_global & rebound)
        found.update(f"{module}:{n}" for n in written & containers if n not in locally_bound - declared_global)
    return found


@functools.lru_cache(maxsize=1)
def _inventory() -> frozenset:
    found: Set[str] = set()
    for path in _production_files():
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except (SyntaxError, UnicodeDecodeError):
            continue
        found |= _find_module_global_caches(tree, _module_name(path))
    return frozenset(found)


@pytest.mark.repo_guard
def test_the_detector_finds_the_known_caches():
    """Self-check: if the AST detector stops finding these, the classification test below is vacuous."""
    found = _inventory()
    for known in (
        "signals.news_catalyst:_FINBERT_PIPELINE",   # global rebound by a function
        "sizing.kelly:_BOOTSTRAP_MEMO",              # module dict written at call time
        "data.historical_store:_market_holidays",    # functools.lru_cache
        "data.market_data:_default_provider",
        "investyo_mcp_server:_readonly_engine",      # functools.cache
    ):
        assert known in found, f"inventory no longer detects {known}"


@pytest.mark.repo_guard
def test_every_module_global_cache_is_classified():
    found = _inventory()
    classified = RESETTABLE_NAMES | set(CLASSIFIED_BENIGN)
    unclassified = sorted(found - classified)
    assert not unclassified, (
        "New module-global cache(s) in production code: " + ", ".join(unclassified) + ".\n"
        "A test that fills one leaves it filled for every later test on the same pytest worker. "
        "Decide which it is and record it in tests/_process_global_caches.py: add it to RESETTABLE "
        "when a test can fill it with a value built from a fake, a patch, a tmp path or a setting "
        "(the root conftest fixture then restores it after each test); otherwise add it to "
        "CLASSIFIED_BENIGN with the reason it needs no reset."
    )
    stale = sorted(classified - found)
    assert not stale, (
        "tests/_process_global_caches.py lists cache(s) that production code no longer has: "
        + ", ".join(stale) + ". Remove them."
    )
