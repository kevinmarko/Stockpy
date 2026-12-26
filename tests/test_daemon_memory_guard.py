"""
tests/test_daemon_memory_guard.py
=================================
OrchestratorDaemon.maybe_warn_on_memory (desktop/daemon_runtime.py), the read-only memory
watch added 2026-11-25 after the Mac mini ran out of RAM
(docs/known_issues/mac_mini_ram_exhaustion_2026_11.md). It logs RSS + host memory, alerts
(dedup_key='daemon_memory') above the thresholds, never raises and never restarts anything.
Fully offline: the memory probes and send_alert are faked; the real pipeline never runs.
"""
from __future__ import annotations

import logging
from unittest import mock

import pytest

import main_orchestrator
import shared.memory_guard as mg
from desktop.daemon_runtime import OrchestratorDaemon
from desktop.run_history_store import RunHistoryStore
from observability.alerts import reset_dedup_state
from settings import settings
from shared.memory_guard import GIB, MemorySnapshot, MemoryUser
from tests._db_isolation import redirect_class_to_memory_db
from tests.test_daemon_runtime import _poll_until


def _snap(avail_gib: float, pressure=None) -> MemorySnapshot:
    return MemorySnapshot(total_bytes=16 * GIB, available_bytes=int(avail_gib * GIB),
                          swap_used_bytes=1 * GIB, swap_total_bytes=6 * GIB,
                          pressure_level=pressure)


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    reset_dedup_state()
    monkeypatch.setattr(settings, "DAEMON_MEMORY_GUARD_ENABLED", True)
    monkeypatch.setattr(settings, "DAEMON_MEMORY_WARN_RSS_GB", 4.0)
    monkeypatch.setattr(settings, "DAEMON_MEMORY_WARN_AVAILABLE_GB", 1.0)
    yield
    reset_dedup_state()


def _probe(monkeypatch, *, rss_gib, snap, users=None):
    monkeypatch.setattr(mg, "process_rss_bytes",
                        lambda pid=None: None if rss_gib is None else int(rss_gib * GIB))
    monkeypatch.setattr(mg, "read_snapshot", lambda: snap)
    monkeypatch.setattr(mg, "top_memory_users", lambda: users)


def _check(context="test"):
    with mock.patch("observability.alerts.send_alert") as fake_send:
        result = OrchestratorDaemon().maybe_warn_on_memory(context=context)
    return result, fake_send


def test_healthy_logs_one_line_and_does_not_alert(monkeypatch, caplog):
    _probe(monkeypatch, rss_gib=0.6, snap=_snap(8.0, pressure=1))
    with caplog.at_level(logging.INFO, logger="OrchestratorDaemon"):
        result, fake_send = _check()
    assert result is None
    fake_send.assert_not_called()
    assert any("Daemon memory (test): RSS 0.60 GiB" in r.message for r in caplog.records)


def test_high_rss_alerts_with_dedup_key(monkeypatch):
    _probe(monkeypatch, rss_gib=5.5, snap=_snap(8.0))
    result, fake_send = _check()
    assert "daemon RSS 5.50 GiB is above DAEMON_MEMORY_WARN_RSS_GB=4" in result
    level, message = fake_send.call_args.args
    assert level == "WARNING" and message == result
    assert fake_send.call_args.kwargs["dedup_key"] == "daemon_memory"


def test_low_host_memory_alerts(monkeypatch):
    _probe(monkeypatch, rss_gib=0.6, snap=_snap(0.4))
    result, fake_send = _check()
    assert "host has only 0.40 GiB available" in result
    fake_send.assert_called_once()


def test_critical_pressure_alerts(monkeypatch):
    _probe(monkeypatch, rss_gib=0.6, snap=_snap(5.0, pressure=4))
    result, _ = _check()
    assert "critical" in result


def test_host_floor_zero_turns_only_the_host_check_off(monkeypatch):
    monkeypatch.setattr(settings, "DAEMON_MEMORY_WARN_AVAILABLE_GB", 0.0)
    _probe(monkeypatch, rss_gib=0.6, snap=_snap(0.1))
    assert _check()[0] is None
    _probe(monkeypatch, rss_gib=9.0, snap=_snap(0.1))
    assert "daemon RSS" in _check()[0]


def test_unmeasurable_is_logged_as_unavailable_never_zero(monkeypatch, caplog):
    _probe(monkeypatch, rss_gib=None, snap=None)
    with caplog.at_level(logging.INFO, logger="OrchestratorDaemon"):
        result, fake_send = _check()
    assert result is None
    fake_send.assert_not_called()
    line = next(r.message for r in caplog.records if "Daemon memory" in r.message)
    assert "RSS unavailable" in line and "host memory unavailable" in line


def test_names_the_biggest_users_in_the_log_and_the_alert(monkeypatch, caplog):
    users = [MemoryUser("Google Chrome", 7 * GIB, 47), MemoryUser("python pytest", 2 * GIB, 1)]
    _probe(monkeypatch, rss_gib=0.6, snap=_snap(0.4), users=users)
    with caplog.at_level(logging.INFO, logger="OrchestratorDaemon"):
        result, _ = _check()
    expected = "Google Chrome 7.0 GiB (47 processes); python pytest 2.0 GiB"
    assert any(r.message.startswith("Memory by app (test)") and expected in r.message
               for r in caplog.records)
    assert f"Biggest users: {expected}." in result


def test_unreadable_users_are_logged_as_unavailable(monkeypatch, caplog):
    _probe(monkeypatch, rss_gib=0.6, snap=_snap(8.0), users=None)
    with caplog.at_level(logging.INFO, logger="OrchestratorDaemon"):
        _check()
    assert any(r.message.startswith("Memory by app (test)") and r.message.endswith("unavailable")
               for r in caplog.records)


def test_disabled_does_nothing(monkeypatch):
    monkeypatch.setattr(settings, "DAEMON_MEMORY_GUARD_ENABLED", False)

    def boom():
        raise AssertionError("must not probe when disabled")

    monkeypatch.setattr(mg, "read_snapshot", boom)
    assert _check()[0] is None


def test_a_probe_failure_never_raises(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("psutil exploded")

    monkeypatch.setattr(mg, "process_rss_bytes", boom)
    assert _check()[0] is None


def test_every_completed_cycle_runs_the_check(monkeypatch):
    async def _fake(*_a, **_k):
        return None

    monkeypatch.setattr(main_orchestrator, "_main_body", _fake)
    monkeypatch.setattr(main_orchestrator.EngineContext, "build",
                        classmethod(lambda cls, *, data_engine=None: cls()))
    seen = []
    monkeypatch.setattr(OrchestratorDaemon, "maybe_warn_on_memory",
                        lambda self, context="timer wake": seen.append(context))
    with redirect_class_to_memory_db(RunHistoryStore):
        d = OrchestratorDaemon()
        d.start()
        try:
            run_id = d.trigger_run(reason="manual").run_id
            assert _poll_until(lambda: f"after run {run_id}" in seen, timeout=5.0), seen
        finally:
            d.shutdown(timeout=2.0)
