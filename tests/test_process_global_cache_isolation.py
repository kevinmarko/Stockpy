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

Evidence and the leaks found: ``docs/known_issues/module_global_cache_test_leaks_2026_11.md``.
"""

from __future__ import annotations

import ast
import functools
import importlib
import os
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
    import api.control_api as control_api

    monkeypatch.setattr(control_api, "_daemon", None)
    snap = snapshot()
    snap.pop("api.control_api:_daemon")  # as if the module had not been imported at setup
    control_api._daemon = MagicMock()
    assert "api.control_api:_daemon" in restore(snap)
    assert control_api._daemon is None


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
        import data.fmp_client as fmp_client
        import data.fmp_feeds_market as fmp_feeds_market
        import data.market_data as market_data
        import db_config
        import engine.advisory as advisory
        import investyo_mcp_server as srv
        import signals.news_catalyst as news_catalyst
        from api import control_api
        from observability import alerts

        # api.control_api: a MagicMock daemon (what tests/test_orchestrator_daemon.py left behind).
        control_api.set_daemon(MagicMock(name="daemon_instance"))
        # observability.alerts: a dedup_key claimed by a real send_alert call.
        alerts.send_alert("INFO", "guard probe", channels=["console"], dedup_key="guard-probe")
        # data.fmp_feeds_market: fixture rows cached under a date range.
        monkeypatch.setattr(
            fmp_client, "economics_calendar",
            lambda from_date=None, to_date=None: [{"event": "GUARD", "date": "2026-08-20 08:30:00", "country": "US"}],
        )
        fmp_feeds_market.fetch_economics_calendar("1999-01-01")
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
        # data.market_data and engine.advisory: singletons built under this test's settings and DB.
        market_data.get_provider()
        advisory._get_transactions_store()

        assert _dirty_names() >= {
            "api.control_api:_daemon",
            "observability.alerts:_dedup_state",
            "data.fmp_feeds_market:_ECON_CALENDAR_CACHE",
            "investyo_mcp_server:_readonly_engine",
            "signals.news_catalyst:_FINBERT_PIPELINE",
            "data.market_data:_default_provider",
            "engine.advisory:_TRANSACTIONS_STORE",
        }, "the leaking test did not fill the caches it is meant to fill"
        _PAIR_RAN["leaker"] = True

    def test_b_the_next_test_starts_with_those_caches_clean(self):
        if not _PAIR_RAN["leaker"]:
            # Run on its own (e.g. -k test_b): nothing was leaked, so only check the state.
            assert _dirty_names() == set()
            return
        from api import control_api

        assert control_api.get_daemon() is None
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
    for root, dirs, files in os.walk(REPO_ROOT):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS and not d.startswith(".")]
        for name in files:
            if name.endswith(".py") and not name.startswith("test_") and name != "conftest.py":
                yield Path(root) / name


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
