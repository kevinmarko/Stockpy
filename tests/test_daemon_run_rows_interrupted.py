"""
tests/test_daemon_run_rows_interrupted.py
=========================================
A daemon cycle killed by a restart (shutdown budget ~25 s, cycles 80-666 s)
used to leave NO ``pipeline_runs`` row: ``record_run`` only ran once the
cycle finished. Now the run thread writes a RUNNING row first
(``RunHistoryStore.record_started``, insert-only) and the next daemon
``start()`` marks leftover RUNNING rows ``interrupted``
(``RunHistoryStore.mark_interrupted``), excluding runs it already owns (the
Control API is served before ``start()``).

Offline; a tmp_path SQLite file shared by the "killed" and the "restarted"
daemon. Hand-written fakes only (``is_running``/``last_result`` are
properties -- tests/test_control_api.py's guard).
"""
from __future__ import annotations

import asyncio
import threading
import time
from datetime import datetime, timezone

import pytest

import desktop.daemon_runtime as daemon_runtime
import main_orchestrator
from desktop.daemon_runtime import OrchestratorDaemon, RunRecord, RunState, TriggerOutcome
from desktop.run_history_store import (
    INTERRUPTED_ERROR,
    INTERRUPTED_STATE,
    RunHistoryStore,
)
from settings import settings


def _poll_until(predicate, *, timeout: float = 5.0, interval: float = 0.01):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        result = predicate()
        if result:
            return result
        time.sleep(interval)
    return False


@pytest.fixture(autouse=True)
def _offline_daemon(monkeypatch, tmp_path):
    monkeypatch.setattr(daemon_runtime.data_engine, "live_data_configured", lambda: False)
    monkeypatch.setattr(
        main_orchestrator.EngineContext, "build",
        classmethod(lambda cls, *, data_engine=None: cls()),
    )
    monkeypatch.setattr(settings, "OUTPUT_DIR", tmp_path / "out")
    monkeypatch.setattr(settings, "RUNTIME_FLAGS_REFRESH_ENABLED", False)
    monkeypatch.setattr(settings, "ROBINHOOD_SCHEDULED_LOGIN_ENABLED", False)
    monkeypatch.setattr(settings, "WEEKLY_DIGEST_ENABLED", False)
    monkeypatch.setattr(settings, "GOOGLE_TRENDS_ENABLED", False)


@pytest.fixture
def db_url(tmp_path):
    return f"sqlite:///{tmp_path / 'runs.db'}"


def _record(run_id: str, state: RunState = RunState.RUNNING) -> RunRecord:
    return RunRecord(
        run_id=run_id, state=state, mode="full",
        started_at=datetime(2026, 11, 20, 17, 11, tzinfo=timezone.utc),
        finished_at=None if state == RunState.RUNNING else datetime(2026, 11, 20, 17, 20, tzinfo=timezone.utc),
        duration_seconds=None if state == RunState.RUNNING else 540.0,
        error=None, reason="interval",
    )


def _row(store: RunHistoryStore, run_id: str) -> dict:
    rows = {r["run_id"]: r for r in store.get_recent(limit=200)}
    return rows.get(run_id)


class TestStoreMethods:
    def test_record_started_inserts_a_running_row(self, db_url):
        store = RunHistoryStore(db_url)
        assert store.record_started(_record("r1")) is True
        row = _row(store, "r1")
        assert row["state"] == "running"
        assert row["finished_at"] is None and row["duration_seconds"] is None

    def test_record_started_never_overwrites_a_final_row(self, db_url):
        store = RunHistoryStore(db_url)
        store.record_run(_record("r1", RunState.SUCCEEDED))
        assert store.record_started(_record("r1")) is False
        assert _row(store, "r1")["state"] == "succeeded"

    def test_record_run_overwrites_the_running_row(self, db_url):
        store = RunHistoryStore(db_url)
        store.record_started(_record("r1"))
        store.record_run(_record("r1", RunState.FAILED))
        assert _row(store, "r1")["state"] == "failed"

    def test_mark_interrupted_skips_excluded_and_terminal_rows(self, db_url):
        store = RunHistoryStore(db_url)
        store.record_started(_record("dead"))
        store.record_started(_record("mine"))
        store.record_run(_record("done", RunState.SUCCEEDED))
        assert store.mark_interrupted(exclude_run_ids=["mine"]) == 1
        dead = _row(store, "dead")
        assert dead["state"] == INTERRUPTED_STATE
        assert dead["error"] == INTERRUPTED_ERROR
        assert dead["finished_at"] is None  # real end time unknown, never guessed
        assert _row(store, "mine")["state"] == "running"
        assert _row(store, "done")["state"] == "succeeded"
        assert store.mark_interrupted() == 1  # "mine" now, idempotent for "dead"

    def test_readonly_store_refuses_both_writes(self, db_url):
        RunHistoryStore(db_url)  # create the table
        ro = RunHistoryStore(db_url, readonly=True)
        with pytest.raises(RuntimeError):
            ro.record_started(_record("r1"))
        with pytest.raises(RuntimeError):
            ro.mark_interrupted()


class TestKilledCycleLeavesARow:
    def test_kill_leaves_running_then_next_start_marks_interrupted(self, db_url, monkeypatch):
        release = threading.Event()

        async def _blocking_body(*_a, **_k):
            while not release.is_set():
                await asyncio.sleep(0.01)

        monkeypatch.setattr(main_orchestrator, "_main_body", _blocking_body)

        killed = OrchestratorDaemon(interval_seconds=0)
        killed._run_history_store = RunHistoryStore(db_url)
        result = killed.trigger_run(reason="interval")
        assert result.outcome == TriggerOutcome.ACCEPTED
        reader = RunHistoryStore(db_url)
        assert _poll_until(lambda: (_row(reader, result.run_id) or {}).get("state") == "running")

        # "Kill": the process is gone before the cycle finishes, so its final
        # record_run never happens. A new daemon process starts.
        restarted = OrchestratorDaemon(interval_seconds=0)
        restarted._run_history_store = RunHistoryStore(db_url)
        restarted.start()
        try:
            row = _row(reader, result.run_id)
            assert row["state"] == INTERRUPTED_STATE
            assert row["error"] == INTERRUPTED_ERROR
        finally:
            release.set()
            restarted.shutdown(timeout=3.0)
            killed.shutdown(timeout=3.0)

    def test_a_run_accepted_before_start_is_not_marked(self, db_url, monkeypatch):
        # The Control API is served before start(): a POST /run can land first.
        release = threading.Event()

        async def _blocking_body(*_a, **_k):
            while not release.is_set():
                await asyncio.sleep(0.01)

        monkeypatch.setattr(main_orchestrator, "_main_body", _blocking_body)
        d = OrchestratorDaemon(interval_seconds=0)
        d._run_history_store = RunHistoryStore(db_url)
        reader = RunHistoryStore(db_url)
        try:
            result = d.trigger_run(reason="manual")
            assert _poll_until(lambda: (_row(reader, result.run_id) or {}).get("state") == "running")
            d.start()
            assert _row(reader, result.run_id)["state"] == "running"
        finally:
            release.set()
        assert _poll_until(lambda: (_row(reader, result.run_id) or {}).get("state") == "succeeded")
        d.shutdown(timeout=3.0)

    def test_finished_run_ends_succeeded_not_running(self, db_url, monkeypatch):
        async def _fast_body(*_a, **_k):
            return None

        monkeypatch.setattr(main_orchestrator, "_main_body", _fast_body)
        d = OrchestratorDaemon(interval_seconds=0)
        d._run_history_store = RunHistoryStore(db_url)
        reader = RunHistoryStore(db_url)
        result = d.trigger_run(reason="manual")
        assert _poll_until(lambda: (_row(reader, result.run_id) or {}).get("state") == "succeeded")
        d.shutdown(timeout=3.0)

    def test_running_row_write_failure_never_blocks_the_run(self, monkeypatch):
        async def _fast_body(*_a, **_k):
            return None

        class _BrokenStore:
            def __init__(self) -> None:
                self.final: list = []

            def record_started(self, record):
                raise RuntimeError("database is locked")

            def record_run(self, record):
                self.final.append(record.state)

            def mark_interrupted(self, exclude_run_ids=()):
                raise RuntimeError("database is locked")

        monkeypatch.setattr(main_orchestrator, "_main_body", _fast_body)
        d = OrchestratorDaemon(interval_seconds=0)
        broken = _BrokenStore()
        d._run_history_store = broken
        d.start()  # mark_interrupted failure is logged, not raised
        result = d.trigger_run(reason="manual")
        assert result.outcome == TriggerOutcome.ACCEPTED
        assert _poll_until(lambda: broken.final == [RunState.SUCCEEDED])
        d.shutdown(timeout=3.0)


class TestStartedBefore:
    def test_rows_started_after_the_cutoff_are_not_marked(self, db_url):
        store = RunHistoryStore(db_url)
        old = _record("old")
        store.record_started(old)
        new = RunRecord(
            run_id="new", state=RunState.RUNNING, mode="full",
            started_at=datetime(2026, 11, 21, 9, 0, tzinfo=timezone.utc), finished_at=None,
            duration_seconds=None, error=None, reason="manual",
        )
        store.record_started(new)
        cutoff = datetime(2026, 11, 21, 8, 0, tzinfo=timezone.utc)
        assert store.mark_interrupted(started_before=cutoff) == 1
        assert _row(store, "old")["state"] == INTERRUPTED_STATE
        assert _row(store, "new")["state"] == "running"


class TestOwnerPid:
    """A duplicate daemon process must not mark a run another LIVE daemon
    still owns (owner pid in progress_json, no schema change)."""

    def _set_owner(self, db_url, run_id, pid, started_at=None):
        import json
        import sqlite3
        from contextlib import closing

        path = db_url.replace("sqlite:///", "")
        with closing(sqlite3.connect(path)) as conn, conn:
            conn.execute(
                "UPDATE pipeline_runs SET progress_json = ? WHERE run_id = ?",
                (json.dumps({"_owner_pid": pid}), run_id),
            )
            if started_at is not None:
                conn.execute(
                    "UPDATE pipeline_runs SET started_at = ? WHERE run_id = ?",
                    (started_at, run_id),
                )

    def test_running_row_records_this_pid_and_hides_it_from_readers(self, db_url):
        import os
        from desktop.run_history_store import _owner_pid, PipelineRun

        store = RunHistoryStore(db_url)
        store.record_started(_record("r1"))
        with store.Session() as s:
            assert _owner_pid(s.get(PipelineRun, "r1").progress_json) == os.getpid()
        assert _row(store, "r1")["progress"] is None

    def test_row_owned_by_another_live_process_is_left_running(self, db_url):
        import subprocess
        import sys

        store = RunHistoryStore(db_url)
        store.record_started(_record("theirs"))
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
        try:
            now = datetime.now(timezone.utc).replace(tzinfo=None).isoformat(sep=" ")
            self._set_owner(db_url, "theirs", child.pid, started_at=now)
            assert store.mark_interrupted() == 0
            assert _row(store, "theirs")["state"] == "running"
        finally:
            child.kill()
            child.wait(timeout=10)
        # Owner gone -> interrupted.
        assert store.mark_interrupted() == 1
        assert _row(store, "theirs")["state"] == INTERRUPTED_STATE

    def test_live_but_very_old_owner_is_treated_as_pid_reuse(self, db_url):
        import os

        store = RunHistoryStore(db_url)
        store.record_started(_record("ancient"))  # started 2026-11-20
        self._set_owner(db_url, "ancient", os.getppid())  # a live, unrelated pid
        assert store.mark_interrupted() == 1

    def test_dead_owner_pid_is_interrupted(self, db_url):
        store = RunHistoryStore(db_url)
        store.record_started(_record("dead"))
        self._set_owner(db_url, "dead", 2_000_000_000)  # no such pid
        assert store.mark_interrupted() == 1
