"""Write-ahead spool for queued watch alerts (batch review 28, br007).

``run_watch_engine`` saves ``watch_state.json`` (consuming the edge) right after it
queues a batch on the background dispatcher, and the pushes go out seconds later.
The batch is therefore written to ``output/watch_alert_spool/`` FIRST, one file per
alert; the dispatcher removes each file after its push, and whatever is left (the
process was stopped, crashed or exited) is replayed as template text at the next
daemon start or the next cycle.

The end-to-end "process died mid-batch" scenarios live in
``tests/test_watch_alert_background_dispatch.py::TestBatchReview28Br007``; this file
covers the spool store itself and the properties around it. No network:
``alerting.notify`` and the commentary generator are faked, and the root conftest
points the spool at a per-test directory and stops the dispatcher thread.
"""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, List, Optional, Tuple

import pytest

import settings as settings_mod
import watch_alert_spool
import watch_engine
from llm import commentary as commentary_mod
from llm.schemas import AlertCommentary
from pipeline import agentic_queue
from watch_engine import WatchAlert

S = settings_mod.settings


def _alert(i: int, **over: Any) -> WatchAlert:
    base = dict(
        symbol=f"SYM{i}",
        rule_type="action_change",
        priority="high",
        title=f"InvestYo 🔄 SYM{i}: HOLD → BUY",
        message=f"SYM{i}: Action changed HOLD → BUY\nConviction: 0.60",
        trigger_detail=f"HOLD → BUY {i}",
    )
    base.update(over)
    return WatchAlert(**base)


@pytest.fixture
def pushes(monkeypatch) -> List[Tuple[str, str, str]]:
    got: List[Tuple[str, str, str]] = []
    lock = threading.Lock()

    def _notify(title, message, priority="default"):
        with lock:
            got.append((title, message, priority))
        return True

    import alerting

    monkeypatch.setattr(alerting, "notify", _notify)
    return got


@pytest.fixture
def commentary_on(monkeypatch):
    monkeypatch.setattr(S, "LLM_COMMENTARY_ENABLED", True)
    monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_PROVIDER", "claude")
    monkeypatch.setattr(S, "ANTHROPIC_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_BACKGROUND", True)


def _generator(monkeypatch, calls: Optional[List[str]] = None) -> None:
    def _gen(alert_skeleton, context=None, **_kw):
        if calls is not None:
            calls.append(alert_skeleton["symbol"])
        return AlertCommentary(body=f"LLM about {alert_skeleton['symbol']}", urgency_hint="normal")

    monkeypatch.setattr(commentary_mod, "generate_alert_commentary", _gen)


def _files() -> List[Path]:
    d = watch_alert_spool.spool_dir()
    return sorted(d.glob("*")) if d.exists() else []


def _run_engine(monkeypatch, alerts: List[WatchAlert], *, token: Optional[int] = None):
    """``run_watch_engine`` with a fixed evaluation result (the spool is what is tested)."""
    monkeypatch.setattr(watch_engine, "load_watch_rules", lambda f: [])
    monkeypatch.setattr(watch_engine, "load_watch_state", lambda p: {})
    monkeypatch.setattr(watch_engine, "evaluate_watch_rules", lambda r, recs, st: (alerts, {}))
    saved: List[Any] = []
    monkeypatch.setattr(watch_engine, "save_watch_state", lambda st, p: saved.append(st))
    out = agentic_queue.run_watch_engine(
        [], rules_file=None, state_path=None, dashboard_url="http://dash", owner_token=token
    )
    return out, saved


class TestStore:
    def test_round_trip_keeps_every_field_and_the_order(self):
        alerts = [_alert(i) for i in range(13)]  # > 10: the sort order must not be lexical-by-digit
        paths = watch_alert_spool.write_batch(alerts, "http://dash")
        assert len(paths) == 13 and all(p.parent == watch_alert_spool.spool_dir() for p in paths)
        entries = watch_alert_spool.load_entries()
        assert [e.alert for e in entries] == alerts
        assert [e.path for e in entries] == paths
        assert {e.dashboard_url for e in entries} == {"http://dash"}
        assert all(e.queued_at.endswith("+00:00") for e in entries)
        assert watch_alert_spool.pending_count() == 13

    def test_a_missing_directory_is_empty_and_is_not_created(self):
        assert not watch_alert_spool.spool_dir().exists()
        assert watch_alert_spool.load_entries() == []
        assert watch_alert_spool.pending_count() == 0
        assert not watch_alert_spool.spool_dir().exists()

    def test_default_directory_is_under_output_dir(self, monkeypatch, tmp_path):
        monkeypatch.setattr(S, "OUTPUT_DIR", tmp_path)
        assert watch_alert_spool.default_spool_dir() == tmp_path / watch_alert_spool.SPOOL_DIRNAME

    def test_write_is_atomic_no_temp_files_are_left(self):
        watch_alert_spool.write_batch([_alert(0), _alert(1)], None)
        assert all(p.suffix == ".json" and not p.name.startswith(".") for p in _files())

    def test_write_batch_is_all_or_nothing(self, monkeypatch):
        real = watch_alert_spool.atomic_write_text
        calls: List[int] = []

        def flaky(path, text, **kw):
            calls.append(1)
            if len(calls) == 3:
                raise OSError("disk full")
            return real(path, text, **kw)

        monkeypatch.setattr(watch_alert_spool, "atomic_write_text", flaky)
        with pytest.raises(OSError):
            watch_alert_spool.write_batch([_alert(i) for i in range(4)], None)
        assert _files() == []  # the two already written were taken back: no half batch to replay

    def test_remove_is_idempotent(self):
        (path,) = watch_alert_spool.write_batch([_alert(0)], None)
        assert watch_alert_spool.remove(path) is True
        assert watch_alert_spool.remove(path) is True  # already gone is fine
        assert watch_alert_spool.pending_count() == 0

    def test_a_corrupt_entry_is_quarantined_not_deleted(self, caplog):
        good = watch_alert_spool.write_batch([_alert(0)], None)
        d = watch_alert_spool.spool_dir()
        (d / "00000000000000000001-0000-deadbeef.json").write_text("{not json", encoding="utf-8")
        (d / "00000000000000000002-0000-feedface.json").write_text(
            json.dumps({"version": 1, "alert": {"symbol": "X"}}), encoding="utf-8"  # fields missing
        )
        with caplog.at_level("WARNING", logger="watch_alert_spool"):
            entries = watch_alert_spool.load_entries()
        assert [e.path for e in entries] == good
        assert sorted(p.name for p in d.glob("*.corrupt")) == [
            "00000000000000000001-0000-deadbeef.json.corrupt",
            "00000000000000000002-0000-feedface.json.corrupt",
        ]
        assert sum("corrupt" in r.getMessage().lower() for r in caplog.records) >= 2
        caplog.clear()
        with caplog.at_level("WARNING", logger="watch_alert_spool"):
            assert len(watch_alert_spool.load_entries()) == 1
        assert not caplog.records  # warned once, not every cycle
        assert watch_alert_spool.pending_count() == 1  # quarantined files are not pending


class TestWriteAhead:
    def test_the_batch_is_on_disk_before_the_first_push_and_leaves_one_by_one(
        self, monkeypatch, commentary_on
    ):
        _generator(monkeypatch)
        counts: List[int] = []
        gate = threading.Event()
        second_push_started = threading.Event()

        def notify(title, message, priority="default"):
            counts.append(watch_alert_spool.pending_count())  # entries on disk during this push
            if len(counts) == 2:
                second_push_started.set()
                gate.wait(5.0)
            return True

        import alerting

        monkeypatch.setattr(alerting, "notify", notify)
        out, saved = _run_engine(monkeypatch, [_alert(0), _alert(1), _alert(2)])
        assert len(out) == 3 and len(saved) == 1  # state saved, as before
        assert second_push_started.wait(5.0)
        # push 1 saw all 3 on disk; push 2 saw 2 (the first was removed after its push)
        assert watch_engine.drain_watch_alerts(0.05) is False  # still in flight at the gate
        assert counts == [3, 2]
        gate.set()
        assert watch_engine.drain_watch_alerts(10.0)
        assert counts == [3, 2, 1]
        assert watch_alert_spool.pending_count() == 0

    def test_a_spool_write_failure_still_queues_the_alerts(self, monkeypatch, commentary_on, pushes, caplog):
        _generator(monkeypatch)

        def boom(*a, **k):
            raise OSError("read-only file system")

        monkeypatch.setattr(watch_alert_spool, "write_batch", boom)
        with caplog.at_level("WARNING"):
            out, saved = _run_engine(monkeypatch, [_alert(0), _alert(1)])
        assert watch_engine.drain_watch_alerts(10.0)
        assert len(out) == 2 and len(pushes) == 2 and len(saved) == 1
        assert any("not spooled" in r.getMessage() for r in caplog.records)

    def test_the_synchronous_path_does_not_use_the_spool(self, monkeypatch, pushes):
        monkeypatch.setattr(S, "LLM_COMMENTARY_ENABLED", False)
        out, saved = _run_engine(monkeypatch, [_alert(0), _alert(1)])
        assert len(pushes) == 2 and len(saved) == 1  # sent before the state was saved
        assert not watch_alert_spool.spool_dir().exists()
        assert watch_engine._DISPATCHER is None

    def test_a_closed_dispatcher_sends_at_once_and_clears_its_entries(
        self, monkeypatch, commentary_on, pushes
    ):
        _generator(monkeypatch)
        watch_engine.submit_watch_alerts([_alert(9)], dashboard_url=None)
        assert watch_engine.flush_watch_alerts(5.0) == 0  # shutdown flush: dispatcher is now closed
        pushes.clear()
        out, _ = _run_engine(monkeypatch, [_alert(0), _alert(1)])
        assert len(out) == 2 and len(pushes) == 2  # sent synchronously as template text
        assert watch_alert_spool.pending_count() == 0


class TestReplay:
    def test_replay_is_template_text_labelled_delayed_and_clears_the_spool(
        self, monkeypatch, commentary_on, pushes
    ):
        calls: List[str] = []
        _generator(monkeypatch, calls)
        watch_alert_spool.write_batch([_alert(0), _alert(1)], "http://dash")
        assert watch_engine.replay_spooled_alerts() == 2
        assert watch_engine.drain_watch_alerts(10.0)
        assert [p[0] for p in pushes] == ["InvestYo 🔄 SYM0: HOLD → BUY", "InvestYo 🔄 SYM1: HOLD → BUY"]
        assert calls == []  # no LLM call on replay
        for _title, message, priority in pushes:
            assert message.startswith("SYM")
            assert "Delayed: queued " in message and "not sent before the daemon stopped" in message
            assert message.endswith("Dashboard: http://dash")
            assert priority == "high"
        assert watch_alert_spool.pending_count() == 0
        assert watch_engine.replay_spooled_alerts() == 0  # never twice

    def test_replay_with_an_empty_spool_starts_no_thread(self, pushes):
        before = {t.name for t in threading.enumerate()}
        assert watch_engine.replay_spooled_alerts() == 0
        assert watch_engine._DISPATCHER is None
        assert "WatchAlertDispatcher" not in {t.name for t in threading.enumerate()} - before

    def test_replay_skips_entries_the_live_dispatcher_is_sending(self, monkeypatch, commentary_on):
        _generator(monkeypatch)
        gate = threading.Event()
        got: List[str] = []

        def slow(title, message, priority="default"):
            gate.wait(5.0)
            got.append(title)
            return True

        import alerting

        monkeypatch.setattr(alerting, "notify", slow)
        _run_engine(monkeypatch, [_alert(0), _alert(1)])
        assert watch_alert_spool.pending_count() == 2  # in flight: on disk, held at the gate
        assert watch_engine.replay_spooled_alerts() == 0
        gate.set()
        assert watch_engine.drain_watch_alerts(10.0)
        assert len(got) == 2
        assert watch_engine.replay_spooled_alerts() == 0

    def test_two_replays_at_once_push_each_alert_once(self, monkeypatch, pushes):
        watch_alert_spool.write_batch([_alert(i) for i in range(5)], None)
        results: List[int] = []
        barrier = threading.Barrier(2)

        def go():
            barrier.wait(5.0)
            results.append(watch_engine.replay_spooled_alerts())

        threads = [threading.Thread(target=go) for _ in range(2)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(10.0)
        assert watch_engine.drain_watch_alerts(10.0)
        assert sum(results) == 5 and len(pushes) == 5

    def test_a_batch_that_failed_before_pushing_is_replayed_by_the_next_cycle(
        self, monkeypatch, commentary_on, pushes, caplog
    ):
        _generator(monkeypatch)

        def broken_process(self, alerts, dashboard_url, *args, **kwargs):
            raise RuntimeError("dispatcher bug")

        # The batch fails before any push (a bug, or `alerting` unavailable): nothing is
        # pushed and, since no push happened, nothing may be removed from the spool.
        with monkeypatch.context() as m:
            m.setattr(watch_engine._AlertDispatcher, "_process", broken_process)
            with caplog.at_level("WARNING", logger="watch_engine"):
                _run_engine(monkeypatch, [_alert(0), _alert(1)])
                assert watch_engine.drain_watch_alerts(10.0)
        assert pushes == [] and watch_alert_spool.pending_count() == 2
        _run_engine(monkeypatch, [])  # the next cycle: no new alerts, replay delivers the leftovers
        assert watch_engine.drain_watch_alerts(10.0)
        assert len(pushes) == 2 and watch_alert_spool.pending_count() == 0

    def test_replay_never_raises(self, monkeypatch, caplog):
        watch_alert_spool.write_batch([_alert(0)], None)  # something to replay, so load_entries runs

        def boom():
            raise RuntimeError("spool unreadable")

        monkeypatch.setattr(watch_alert_spool, "load_entries", boom)
        with caplog.at_level("WARNING", logger="watch_engine"):
            assert watch_engine.replay_spooled_alerts() == 0
        assert any("spool" in r.getMessage().lower() for r in caplog.records)


class TestFlushReport:
    def test_the_shutdown_warning_says_how_many_alerts_wait_in_the_spool(
        self, monkeypatch, commentary_on, caplog
    ):
        _generator(monkeypatch)
        gate = threading.Event()

        def slow(title, message, priority="default"):
            gate.wait(3.0)
            return True

        import alerting

        monkeypatch.setattr(alerting, "notify", slow)
        _run_engine(monkeypatch, [_alert(0), _alert(1), _alert(2)])
        with caplog.at_level("WARNING", logger="watch_engine"):
            left = watch_engine.flush_watch_alerts(0.3)
        gate.set()
        assert left >= 1
        msg = next(r.getMessage() for r in caplog.records if "not sent" in r.getMessage())
        assert "3 alert(s) are in the spool and replay at the next start" in msg
