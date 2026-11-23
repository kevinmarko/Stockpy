"""Regression tests: module-global caches must not carry one test's state into the next.

A test that reaches production code which caches into a module global
(``global _X; _X = ...``) leaves that value behind for every later test on the
same xdist worker unless something restores it. The leak proven here
(docs/known_issues/module_global_cache_test_leaks_2026_11.md):
``engine.advisory._FORECASTING_ENGINE`` was built by the first test that
called ``evaluate()``, with a ``ForecastTracker`` bound to that test's
per-test temp DB (root ``conftest.py::_isolate_forecast_tracker_db_in_tests``).
Every later ``evaluate()`` on the worker recorded its forecasts into the first
test's DB, so its own isolated DB stayed empty.

The fix is root ``conftest.py::_reset_advisory_engine_singletons_in_tests``.
These tests run in file order on one worker (``xdist_group``): the first test
builds every singleton, the second asserts the reset ran before it, and the
third checks the behaviour the leak broke.
"""
from __future__ import annotations

import sqlite3
import unittest.mock as mock

import pytest

from tests.test_advisory import _make_account_snapshot, _make_bars, _make_market_provider

pytestmark = pytest.mark.xdist_group("module_global_cache_isolation")


def _build_all_advisory_singletons() -> None:
    import engine.advisory as adv

    adv._get_forecasting_engine()
    adv._get_transactions_store()
    adv._get_historical_store()
    adv._get_strategy_engine(adv._TRANSACTIONS_STORE)
    adv._get_processing_engine()
    adv._get_garch_estimator()


def test_1_a_test_that_builds_the_advisory_singletons():
    import engine.advisory as adv
    from conftest import _ADVISORY_SINGLETONS

    _build_all_advisory_singletons()
    for name in _ADVISORY_SINGLETONS:
        assert getattr(adv, name) is not None, f"{name} was not built"


def test_2_the_next_test_starts_with_them_unbuilt():
    """Fails without the reset fixture: test_1's objects would still be here."""
    import engine.advisory as adv
    from conftest import _ADVISORY_SINGLETONS

    leaked = {name: type(getattr(adv, name)).__name__
              for name in _ADVISORY_SINGLETONS if getattr(adv, name) is not None}
    assert leaked == {}, f"engine.advisory singletons leaked from an earlier test: {leaked}"


def test_3_evaluate_records_forecasts_into_this_tests_own_tracker_db():
    """The behaviour the leak broke: with a leaked engine, this test's own
    isolated DB stayed empty (0 rows) because the writes went to an earlier
    test's DB."""
    _build_all_advisory_singletons()  # leave something behind for any later test, too

    import engine.advisory as adv
    from engine.advisory import evaluate
    from forecasting.forecast_tracker import ForecastTracker
    from transactions_store import TransactionsStore

    # The singletons this test just built must already be bound to this test's DB.
    own_db = ForecastTracker()._db_path
    assert adv._FORECASTING_ENGINE._tracker._db_path == own_db

    market = _make_market_provider(
        price=100.0, bars=_make_bars(252, 100.0), fundamentals={"sector": "Technology"},
    )
    with mock.patch("engine.advisory.StrategyEngine") as mock_se:
        mock_se.return_value.evaluate_security.return_value = {
            "Action Signal": "HOLD", "Score": 50, "Kelly Target": 0.02,
        }
        evaluate(
            "TEST", None, market, _make_account_snapshot(),
            transactions_store=TransactionsStore(db_url="sqlite:///:memory:"),
            historical_store=None,
        )

    with sqlite3.connect(own_db) as conn:
        rows = conn.execute("SELECT COUNT(*) FROM forecast_errors").fetchone()[0]
    assert rows > 0, "evaluate() recorded no forecasts into this test's own tracker DB"
