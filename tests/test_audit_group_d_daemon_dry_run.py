"""Audit group D (w224): the warm daemon honors ``settings.DRY_RUN``.

``OrchestratorDaemon._run_one_cycle`` used to pass only the ``--dry-run`` CLI
flag to ``_main_body``; the one-shot CLI path uses ``dry_run or settings.DRY_RUN``.
With ``DRY_RUN=true`` the daemon therefore kept placing paper orders.
"""
from __future__ import annotations

import pytest

import main_orchestrator
from desktop.daemon_runtime import OrchestratorDaemon, RunState
from settings import settings
from tests._db_isolation import redirect_class_to_memory_db
from desktop.run_history_store import RunHistoryStore
from tests.test_daemon_runtime import _poll_until  # noqa: F401  (shared helper)


@pytest.fixture(autouse=True)
def _cheap_engines(monkeypatch):
    monkeypatch.setattr(
        main_orchestrator.EngineContext, "build",
        classmethod(lambda cls, *, data_engine=None: cls()),
    )
    with redirect_class_to_memory_db(RunHistoryStore):
        yield


def _run_once(monkeypatch, *, cli_dry_run: bool, setting: bool):
    seen: list[bool] = []

    async def _fake(effective_dry_run, *a, **k):
        seen.append(effective_dry_run)

    monkeypatch.setattr(main_orchestrator, "_main_body", _fake)
    monkeypatch.setattr(settings, "DRY_RUN", setting)
    d = OrchestratorDaemon(dry_run=cli_dry_run)
    d.start()
    try:
        assert d.trigger_run(reason="manual").run_id
        assert _poll_until(lambda: not d.is_running, timeout=5.0)
        assert d.status()["last_run"].state == RunState.SUCCEEDED
        status_dry = d.status()["dry_run"]
    finally:
        d.shutdown(timeout=2.0)
    return seen, status_dry


@pytest.mark.parametrize(
    "cli,setting,expected",
    [(False, False, False), (True, False, True), (False, True, True), (True, True, True)],
)
def test_cycle_passes_effective_dry_run(monkeypatch, cli, setting, expected):
    seen, status_dry = _run_once(monkeypatch, cli_dry_run=cli, setting=setting)
    assert seen == [expected]
    assert status_dry is expected


def test_setting_flip_between_cycles_is_picked_up(monkeypatch):
    seen: list[bool] = []

    async def _fake(effective_dry_run, *a, **k):
        seen.append(effective_dry_run)

    monkeypatch.setattr(main_orchestrator, "_main_body", _fake)
    monkeypatch.setattr(settings, "DRY_RUN", False)
    d = OrchestratorDaemon()
    d.start()
    try:
        d.trigger_run(reason="manual")
        assert _poll_until(lambda: not d.is_running and len(seen) == 1, timeout=5.0)
        monkeypatch.setattr(settings, "DRY_RUN", True)
        d.trigger_run(reason="manual")
        assert _poll_until(lambda: not d.is_running and len(seen) == 2, timeout=5.0)
    finally:
        d.shutdown(timeout=2.0)
    assert seen == [False, True]
