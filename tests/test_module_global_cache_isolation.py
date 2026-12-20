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

Four in-process caches leaked the same way and are now cleared by root
``conftest.py::_reset_network_source_caches_in_tests``: the economics-calendar
cache, the stale-quote fallback price cache, the frozen-quote detector's state
and the alert dedup table. ``test_4`` fills each through its real code path
and ``test_5`` asserts the next test starts with all four empty.

``test_6``/``test_7`` do the same for the in-process Control API's attached daemon
(``api.control_api._daemon``), reset by root
``conftest.py::_isolate_daemon_control_api_in_tests``.
"""
from __future__ import annotations

import sqlite3
from contextlib import closing
import unittest.mock as mock
from datetime import datetime, timedelta, timezone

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

    with closing(sqlite3.connect(own_db)) as conn, conn:
        rows = conn.execute("SELECT COUNT(*) FROM forecast_errors").fetchone()[0]
    assert rows > 0, "evaluate() recorded no forecasts into this test's own tracker DB"


def test_4_a_test_that_fills_the_in_process_caches(tmp_path, monkeypatch):
    import data.fmp_feeds_market as feeds
    import data.frozen_quote_detector as fqd
    import observability.alerts as alerts
    import pilots.price_provider as pp
    from settings import settings

    # Economics calendar: a fake FMP payload is cached under its date key.
    with mock.patch("data.fmp_client.economics_calendar",
                    return_value=[{"event": "CPI MoM", "date": "2026-08-20"}]):
        assert feeds.fetch_economics_calendar(from_date="2026-08-01")
    # Stale-quote fallback: "price unknown" is cached for the symbol.
    monkeypatch.setattr(settings, "PAPER_FILL_STALE_QUOTE_FALLBACK_ENABLED", False)
    assert pp._fresh_fallback_mark("ET", "quote is stale") is None
    # Frozen-quote detector: state is loaded from, and bound to, this OUTPUT_DIR.
    monkeypatch.setattr(settings, "OUTPUT_DIR", str(tmp_path))
    now = datetime.now(timezone.utc)
    quote = mock.MagicMock(source="fmp", timestamp=now - timedelta(days=30))
    fqd.observe_quotes({"ET": quote}, now - timedelta(days=1), now=now)
    # Alert dedup: the key is recorded when the alert is dispatched.
    monkeypatch.setattr(alerts, "_active_channels", lambda: ["console"])
    alerts.send_alert("CRITICAL", "kill switch activated", dedup_key="kill_switch_activate")

    assert feeds._ECON_CALENDAR_CACHE
    assert "ET" in pp._STALE_FALLBACK_CACHE
    assert "ET" in (fqd._STATE or {})
    assert "kill_switch_activate" in alerts._dedup_state


def test_5_the_next_test_starts_with_them_empty():
    """Fails without the four resets: each cache would still hold test_4's
    values. Each one was shown to change a later test's result: its own FMP
    mock never ran, a fresh fallback price came back as unknown, an earlier
    test's symbol appeared in its own frozen-quote report, and a real alert
    was suppressed."""
    import data.fmp_feeds_market as feeds
    import data.frozen_quote_detector as fqd
    import observability.alerts as alerts
    import pilots.price_provider as pp

    leaked = {
        "data.fmp_feeds_market._ECON_CALENDAR_CACHE": dict(feeds._ECON_CALENDAR_CACHE),
        "pilots.price_provider._STALE_FALLBACK_CACHE": dict(pp._STALE_FALLBACK_CACHE),
        "data.frozen_quote_detector._STATE": fqd._STATE,
        "observability.alerts._dedup_state": dict(alerts._dedup_state),
    }
    leaked = {name: value for name, value in leaked.items() if value}
    assert leaked == {}, f"in-process caches leaked from an earlier test: {leaked}"


def test_6_a_test_that_attaches_a_fake_daemon_to_the_control_api():
    from api import control_api

    control_api.set_daemon(mock.MagicMock(name="fake_daemon"))
    assert control_api.get_daemon() is not None


def test_7_the_next_test_sees_no_daemon_attached():
    """Fails without the reset in ``_isolate_daemon_control_api_in_tests``:
    test_6's mock would still be attached and ``GET /health`` would report
    ``daemon_alive: True`` with no daemon (as after
    ``tests/test_orchestrator_daemon.py::TestRunForeverHappyPath``)."""
    from fastapi.testclient import TestClient

    from api import control_api

    assert control_api.get_daemon() is None
    assert TestClient(control_api.app).get("/health").json()["daemon_alive"] is False
