"""Durable watch-alert outbox (batch review 28 br007).

Watch rules are edge-triggered and ``run_watch_engine`` saves the watch state right
after queueing a batch to the background dispatcher.  Without a persisted copy, a
daemon stop before the push loses the edge for good.  These tests pin the outbox:
written before the queue, emptied per alert after the push, replayed (marked
Delayed, template text only) at the next start, with an age bound and honest
handling of corrupt files.  No network: ``alerting.notify`` is faked.
"""

from __future__ import annotations

import json
import re
import time
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List

import pytest

import settings as settings_mod
import watch_engine
from llm import commentary as commentary_mod
from pipeline import agentic_queue
from watch_engine import WatchAlert

S = settings_mod.settings
REPO = Path(__file__).resolve().parent.parent


def _alert(i: int) -> WatchAlert:
    return WatchAlert(
        symbol=f"SYM{i}",
        rule_type="action_change",
        priority="default",
        title=f"Alert {i}",
        message=f"template {i}",
        trigger_detail=f"detail {i}",
    )


@pytest.fixture(autouse=True)
def out_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(S, "OUTPUT_DIR", tmp_path)
    return tmp_path


@pytest.fixture
def outbox_file(out_dir) -> Path:
    return out_dir / "watch_alert_outbox.json"


def _titles_in(path: Path) -> List[str]:
    if not path.exists():
        return []
    return [e["alert"]["title"] for e in json.loads(path.read_text())["alerts"]]


@pytest.fixture
def pushes(monkeypatch) -> List[Dict[str, Any]]:
    captured: List[Dict[str, Any]] = []
    lock = threading.Lock()

    def _notify(title, message, priority="default"):
        with lock:
            captured.append(
                {"title": title, "message": message, "thread": threading.current_thread().name}
            )

    import alerting

    monkeypatch.setattr(alerting, "notify", _notify)
    return captured


@pytest.fixture
def commentary_on(monkeypatch):
    monkeypatch.setattr(S, "LLM_COMMENTARY_ENABLED", True)
    monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_PROVIDER", "claude")
    monkeypatch.setattr(S, "ANTHROPIC_API_KEY", "test-key", raising=False)
    monkeypatch.setattr(S, "LLM_COMMENTARY_ALERT_BACKGROUND", True)


def _no_llm(monkeypatch) -> List[Any]:
    calls: List[Any] = []

    def _gen(alert_skeleton, context=None, **_kw):
        calls.append(alert_skeleton)
        return None

    monkeypatch.setattr(commentary_mod, "generate_alert_commentary", _gen)
    return calls


def _drain():
    assert watch_engine.drain_watch_alerts(10.0), "dispatcher did not drain"


def _entry(i: int, age_hours: float = 0.0, **over) -> Dict[str, Any]:
    e = {
        "id": f"id{i}",
        "queued_at": (datetime.now(timezone.utc) - timedelta(hours=age_hours)).isoformat(),
        "dashboard_url": None,
        "alert": {
            "symbol": f"SYM{i}",
            "rule_type": "action_change",
            "priority": "default",
            "title": f"Alert {i}",
            "message": f"template {i}",
            "trigger_detail": f"detail {i}",
        },
    }
    e.update(over)
    return e


def _seed(path: Path, entries: List[Dict[str, Any]]) -> None:
    path.write_text(json.dumps({"version": 1, "alerts": entries}))


class TestWriteBeforeSend:
    def test_submit_persists_the_batch_before_it_is_pushed(self, monkeypatch, outbox_file, commentary_on):
        # The commentary phase holds the push back; the outbox must already have the batch.
        release = threading.Event()

        def slow(alert_skeleton, context=None, **_kw):
            release.wait(5.0)
            return None

        monkeypatch.setattr(commentary_mod, "generate_alert_commentary", slow)
        import alerting

        monkeypatch.setattr(alerting, "notify", lambda **kw: None)
        watch_engine.submit_watch_alerts([_alert(0), _alert(1), _alert(2)], dashboard_url="http://d")
        assert _titles_in(outbox_file) == ["Alert 0", "Alert 1", "Alert 2"]
        data = json.loads(outbox_file.read_text())
        assert data["version"] == 1
        first = data["alerts"][0]
        assert re.fullmatch(r"[0-9a-f]{32}", first["id"])
        assert first["dashboard_url"] == "http://d"
        assert datetime.fromisoformat(first["queued_at"]).tzinfo is not None
        assert first["alert"]["trigger_detail"] == "detail 0"
        release.set()
        _drain()

    def test_a_normal_drain_empties_the_outbox(self, monkeypatch, pushes, outbox_file, commentary_on):
        _no_llm(monkeypatch)
        watch_engine.submit_watch_alerts([_alert(0), _alert(1)], dashboard_url=None)
        _drain()
        assert [p["title"] for p in pushes] == ["Alert 0", "Alert 1"]
        assert _titles_in(outbox_file) == []
        assert not outbox_file.exists()

    def test_run_watch_engine_saves_state_and_holds_the_batch_until_sent(
        self, monkeypatch, outbox_file, commentary_on
    ):
        """The br007 scenario end to end: state saved, batch still durable."""
        release = threading.Event()

        def slow(alert_skeleton, context=None, **_kw):
            release.wait(5.0)
            return None

        monkeypatch.setattr(commentary_mod, "generate_alert_commentary", slow)
        import alerting

        monkeypatch.setattr(alerting, "notify", lambda **kw: None)
        saved: List[Any] = []
        alerts = [_alert(0), _alert(1)]
        monkeypatch.setattr(watch_engine, "load_watch_rules", lambda f: [])
        monkeypatch.setattr(watch_engine, "load_watch_state", lambda p: None)
        monkeypatch.setattr(watch_engine, "evaluate_watch_rules", lambda r, recs, st: (alerts, None))
        monkeypatch.setattr(watch_engine, "save_watch_state", lambda st, p: saved.append(p))
        agentic_queue.run_watch_engine(
            [], rules_file=None, state_path="state.json", dashboard_url=None, owner_token=None
        )
        assert saved == ["state.json"]  # the edge is consumed ...
        assert _titles_in(outbox_file) == ["Alert 0", "Alert 1"]  # ... but the alerts are durable
        release.set()
        _drain()
        assert _titles_in(outbox_file) == []


class TestStopMidBatchAndReplay:
    def test_a_stop_mid_batch_leaves_only_the_unsent_and_replay_sends_them(
        self, monkeypatch, outbox_file, commentary_on
    ):
        calls = _no_llm(monkeypatch)
        gate = threading.Event()
        in_second = threading.Event()
        records: List[Dict[str, Any]] = []
        import alerting

        def _notify(title, message, priority="default"):
            me = threading.current_thread().name
            records.append({"title": title, "message": message, "thread": me})
            if me == "WatchAlertDispatcher" and title == "Alert 1":
                in_second.set()
                gate.wait(10.0)  # the "process dies" here: the push never returns

        monkeypatch.setattr(alerting, "notify", _notify)
        watch_engine.submit_watch_alerts([_alert(0), _alert(1), _alert(2)], dashboard_url=None)
        assert in_second.wait(10.0)
        # Alert 0 was pushed and removed; 1 (in flight) and 2 are still owed.
        assert _titles_in(outbox_file) == ["Alert 1", "Alert 2"]

        llm_calls_before = len(calls)  # the original batch's own commentary phase
        counts = watch_engine.replay_watch_alert_outbox()
        replayed = [r for r in records if r["thread"] != "WatchAlertDispatcher"]
        assert counts == {"replayed": 2, "failed": 0, "expired": 0, "malformed": 0}
        assert all(r["message"].startswith("(Delayed: queued ") for r in replayed)
        assert all("; not sent before the daemon stopped)\n" in r["message"] for r in replayed)
        assert [r["title"] for r in replayed] == ["[Delayed] Alert 1", "[Delayed] Alert 2"]
        assert replayed[0]["message"].endswith("\ntemplate 1")
        assert len(calls) == llm_calls_before  # template text only: no LLM at startup
        assert not outbox_file.exists()
        gate.set()
        _drain()

    def test_delayed_line_uses_eastern_time(self, monkeypatch, pushes, outbox_file):
        # The queued_at below is a fixed date (the assertion needs its exact ET
        # rendering), so lift the expiry or the entry ages out of the 24h window.
        monkeypatch.setattr(S, "WATCH_ALERT_OUTBOX_MAX_AGE_HOURS", 1e7)
        _seed(outbox_file, [_entry(0, queued_at="2026-12-10T15:30:00+00:00")])
        watch_engine.replay_watch_alert_outbox()
        assert pushes[0]["message"].startswith("(Delayed: queued 2026-12-10 10:30 ET; not sent before the daemon stopped)\n")

    def test_replay_keeps_the_dashboard_link(self, monkeypatch, pushes, outbox_file):
        _seed(outbox_file, [_entry(0, dashboard_url="http://dash")])
        watch_engine.replay_watch_alert_outbox()
        assert "http://dash" in pushes[0]["message"]


class TestExpiryAndBadFiles:
    def test_expired_entries_are_dropped_not_sent(self, monkeypatch, pushes, outbox_file, caplog):
        monkeypatch.setattr(S, "WATCH_ALERT_OUTBOX_MAX_AGE_HOURS", 24.0)
        _seed(outbox_file, [_entry(0, age_hours=30), _entry(1, age_hours=1)])
        with caplog.at_level("INFO", logger="watch_engine"):
            counts = watch_engine.replay_watch_alert_outbox()
        assert counts == {"replayed": 1, "failed": 0, "expired": 1, "malformed": 0}
        assert [p["title"] for p in pushes] == ["[Delayed] Alert 1"]
        assert not outbox_file.exists()
        text = caplog.text
        assert "SYM0" in text and "action_change" in text  # the drop is named
        assert "replayed 1 sent, 0 failed (kept for the next start), 1 expired, 0 malformed" in text

    def test_explicit_max_age_overrides_the_setting(self, pushes, outbox_file):
        _seed(outbox_file, [_entry(0, age_hours=2)])
        assert watch_engine.replay_watch_alert_outbox(max_age_hours=1.0)["expired"] == 1
        assert pushes == []

    def test_malformed_entries_are_dropped_with_a_warning(self, pushes, outbox_file, caplog):
        bad = _entry(0)
        del bad["alert"]["trigger_detail"]
        _seed(outbox_file, [bad, {"id": "x"}, _entry(1)])
        with caplog.at_level("WARNING", logger="watch_engine"):
            counts = watch_engine.replay_watch_alert_outbox()
        assert counts == {"replayed": 1, "failed": 0, "expired": 0, "malformed": 2}
        assert [p["title"] for p in pushes] == ["[Delayed] Alert 1"]
        assert "malformed" in caplog.text
        assert not outbox_file.exists()

    def test_corrupt_file_is_kept_aside_and_replay_returns_zeros(self, pushes, outbox_file, out_dir, caplog):
        outbox_file.write_text("{not json")
        with caplog.at_level("WARNING", logger="watch_engine"):
            counts = watch_engine.replay_watch_alert_outbox()
        assert counts == {"replayed": 0, "failed": 0, "expired": 0, "malformed": 0}
        assert pushes == []
        assert not outbox_file.exists()
        kept = list(out_dir.glob("watch_alert_outbox.json.corrupt-*"))
        assert len(kept) == 1 and kept[0].read_text() == "{not json"
        assert str(outbox_file) in caplog.text

    def test_missing_outbox_is_a_noop_and_creates_no_file(self, pushes, outbox_file, out_dir):
        assert watch_engine.replay_watch_alert_outbox() == {"replayed": 0, "failed": 0, "expired": 0, "malformed": 0}
        assert not outbox_file.exists()
        assert list(out_dir.iterdir()) == []

    def test_replay_never_raises(self, monkeypatch):
        monkeypatch.setattr(watch_engine, "_outbox_load", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        assert watch_engine.replay_watch_alert_outbox() == {"replayed": 0, "failed": 0, "expired": 0, "malformed": 0}


class TestDiskFailureNeverDropsAlerts:
    def test_a_failed_outbox_write_still_queues_and_sends(self, monkeypatch, pushes, outbox_file, commentary_on, caplog):
        _no_llm(monkeypatch)

        def _boom(path, entries):
            raise OSError("disk full")

        monkeypatch.setattr(watch_engine, "_outbox_write_locked", _boom)
        with caplog.at_level("WARNING", logger="watch_engine"):
            watch_engine.submit_watch_alerts([_alert(0), _alert(1)], dashboard_url=None)
            _drain()
        assert [p["title"] for p in pushes] == ["Alert 0", "Alert 1"]
        assert "not persisted" in caplog.text
        assert not outbox_file.exists()


class TestReviewFollowUps:
    """Findings of the independent review of PR #1703."""

    @pytest.fixture(autouse=True)
    def _no_waits(self, monkeypatch):
        monkeypatch.setattr(watch_engine, "_REPLAY_RETRY_WAITS_SECONDS", (0.0, 0.0))
        monkeypatch.setattr(S, "ALERT_NTFY_TOPIC", "topic", raising=False)

    def _notify(self, monkeypatch, results):
        """notify returns the next value of ``results`` (False = push failed)."""
        import alerting

        seen: List[str] = []
        it = iter(results)

        def _n(title, message, priority="default"):
            seen.append(title)
            return next(it, True)

        monkeypatch.setattr(alerting, "notify", _n)
        return seen

    def test_a_failed_push_keeps_the_entry_and_is_retried(self, monkeypatch, outbox_file):
        _seed(outbox_file, [_entry(0), _entry(1)])
        # attempt 1: Alert 0 fails, Alert 1 ok; attempt 2: Alert 0 ok
        seen = self._notify(monkeypatch, [False, True, True])
        counts = watch_engine.replay_watch_alert_outbox()
        assert counts == {"replayed": 2, "failed": 0, "expired": 0, "malformed": 0}
        assert seen == ["[Delayed] Alert 0", "[Delayed] Alert 1", "[Delayed] Alert 0"]
        assert not outbox_file.exists()

    def test_an_entry_that_keeps_failing_stays_for_the_next_start(self, monkeypatch, outbox_file, caplog):
        _seed(outbox_file, [_entry(0), _entry(1)])
        seen = self._notify(monkeypatch, [False, True] + [False] * 5)
        with caplog.at_level("INFO", logger="watch_engine"):
            counts = watch_engine.replay_watch_alert_outbox()
        assert counts == {"replayed": 1, "failed": 1, "expired": 0, "malformed": 0}
        assert seen.count("[Delayed] Alert 0") == watch_engine._REPLAY_ATTEMPTS  # 3 attempts in all
        assert _titles_in(outbox_file) == ["Alert 0"]
        assert "replayed 1 sent, 1 failed (kept for the next start), 0 expired, 0 malformed" in caplog.text

    def test_a_raising_push_also_keeps_the_entry(self, monkeypatch, outbox_file):
        import alerting

        def _boom(**kw):
            raise RuntimeError("network down")

        monkeypatch.setattr(alerting, "notify", _boom)
        _seed(outbox_file, [_entry(0)])
        counts = watch_engine.replay_watch_alert_outbox()
        assert counts["failed"] == 1 and counts["replayed"] == 0
        assert _titles_in(outbox_file) == ["Alert 0"]

    def test_send_one_alert_reports_the_push_result(self):
        assert watch_engine._send_one_alert(_alert(0), None, None, lambda **kw: False) is False
        assert watch_engine._send_one_alert(_alert(0), None, None, lambda **kw: True) is True
        assert watch_engine._send_one_alert(_alert(0), None, None, lambda **kw: None) is True

        def _boom(**kw):
            raise RuntimeError("x")

        assert watch_engine._send_one_alert(_alert(0), None, None, _boom) is False

    def test_no_topic_means_no_retry_wait_and_the_entry_is_kept(self, monkeypatch, outbox_file):
        monkeypatch.setattr(S, "ALERT_NTFY_TOPIC", "", raising=False)
        monkeypatch.setattr(watch_engine, "_REPLAY_RETRY_WAITS_SECONDS", (999.0, 999.0))
        seen = self._notify(monkeypatch, [False] * 5)
        _seed(outbox_file, [_entry(0)])
        t0 = time.monotonic()
        counts = watch_engine.replay_watch_alert_outbox()
        assert time.monotonic() - t0 < 5.0
        assert len(seen) == 1 and counts["failed"] == 1
        assert _titles_in(outbox_file) == ["Alert 0"]

    def test_pruning_happens_even_when_alerting_cannot_be_imported(self, monkeypatch, outbox_file):
        import builtins

        real_import = builtins.__import__

        def _fail(name, *a, **kw):
            if name == "alerting":
                raise ImportError("broken")
            return real_import(name, *a, **kw)

        _seed(outbox_file, [_entry(0, age_hours=48), {"junk": 1}, _entry(1)])
        monkeypatch.setattr(builtins, "__import__", _fail)
        counts = watch_engine.replay_watch_alert_outbox()
        monkeypatch.setattr(builtins, "__import__", real_import)
        assert counts == {"replayed": 0, "failed": 1, "expired": 1, "malformed": 1}
        assert _titles_in(outbox_file) == ["Alert 1"]  # only the unsent, valid entry remains

    def test_malformed_entries_without_an_id_are_removed(self, pushes, outbox_file):
        bad_no_id = _entry(0)
        del bad_no_id["id"]
        _seed(outbox_file, [bad_no_id, "not a dict", None, _entry(1)])
        counts = watch_engine.replay_watch_alert_outbox()
        assert counts["malformed"] == 3 and counts["replayed"] == 1
        assert not outbox_file.exists()

    def test_remove_ignores_none_ids(self, outbox_file):
        _seed(outbox_file, [_entry(0)])
        watch_engine._outbox_remove([None])
        assert _titles_in(outbox_file) == ["Alert 0"]

    def test_an_unreadable_file_is_never_overwritten(self, monkeypatch, outbox_file, out_dir):
        _seed(outbox_file, [_entry(0)])
        original = outbox_file.read_text()
        real = Path.read_text

        def _eio(self, *a, **kw):
            if self.name == "watch_alert_outbox.json":
                raise OSError("EIO")
            return real(self, *a, **kw)

        monkeypatch.setattr(Path, "read_text", _eio)
        assert watch_engine._outbox_add([_entry(9)]) is False  # "not persisted", alert still queued
        watch_engine._outbox_remove(["id0"])  # logged and skipped
        monkeypatch.setattr(Path, "read_text", real)
        assert outbox_file.read_text() == original
        assert list(out_dir.glob("*.corrupt-*")) == []

    def test_undecodable_content_is_set_aside(self, outbox_file, out_dir):
        outbox_file.write_bytes(b"\xff\xfe\x00bad")
        assert watch_engine._outbox_load() == []
        assert len(list(out_dir.glob("watch_alert_outbox.json.corrupt-*"))) == 1

    def test_a_busy_cross_process_lock_fails_the_add_without_raising_or_blocking(
        self, monkeypatch, outbox_file
    ):
        import fcntl

        monkeypatch.setattr(watch_engine, "_OUTBOX_FLOCK_TIMEOUT_SECONDS", 0.3)
        lock_path = outbox_file.with_name(outbox_file.name + ".lock")
        holder = open(lock_path, "a+")  # another process holds the lock
        try:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            t0 = time.monotonic()
            assert watch_engine._outbox_add([_entry(0)]) is False
            assert time.monotonic() - t0 < 3.0
            watch_engine._outbox_remove(["id0"])  # skipped, no raise
        finally:
            holder.close()
        assert watch_engine._outbox_add([_entry(0)]) is True  # free again
        assert _titles_in(outbox_file) == ["Alert 0"]

    def test_a_busy_lock_still_queues_and_sends_the_alert(self, monkeypatch, pushes, outbox_file, commentary_on):
        import fcntl

        _no_llm(monkeypatch)
        monkeypatch.setattr(watch_engine, "_OUTBOX_FLOCK_TIMEOUT_SECONDS", 0.2)
        holder = open(outbox_file.with_name(outbox_file.name + ".lock"), "a+")
        try:
            fcntl.flock(holder.fileno(), fcntl.LOCK_EX)
            watch_engine.submit_watch_alerts([_alert(0)], dashboard_url=None)
            _drain()
        finally:
            holder.close()
        assert [p["title"] for p in pushes] == ["Alert 0"]



class TestBatchReview29KeepFailedLivePushes:
    """br004 (operator 2026-12-18): a live push that fails with a topic configured
    stays in the outbox for the next start's [Delayed] replay; with no topic the
    entry is removed (replaying to nowhere helps nobody)."""

    def _failing_notify(self, monkeypatch, *, raises=False):
        import alerting

        def _notify(title, message, priority="default"):
            if raises:
                raise RuntimeError("ntfy down")
            return False

        monkeypatch.setattr(alerting, "notify", _notify)

    def test_a_failed_live_push_stays_in_the_outbox(self, monkeypatch, outbox_file, commentary_on, caplog):
        _no_llm(monkeypatch)
        monkeypatch.setattr(S, "ALERT_NTFY_TOPIC", "topic", raising=False)
        self._failing_notify(monkeypatch)
        with caplog.at_level("WARNING", logger=watch_engine.logger.name):
            watch_engine.submit_watch_alerts([_alert(0), _alert(1)], dashboard_url=None)
            _drain()
        assert _titles_in(outbox_file) == ["Alert 0", "Alert 1"]
        assert any("kept in the outbox" in r.getMessage() for r in caplog.records)

    def test_a_raising_live_push_stays_in_the_outbox(self, monkeypatch, outbox_file, commentary_on):
        _no_llm(monkeypatch)
        monkeypatch.setattr(S, "ALERT_NTFY_TOPIC", "topic", raising=False)
        self._failing_notify(monkeypatch, raises=True)
        watch_engine.submit_watch_alerts([_alert(0)], dashboard_url=None)
        _drain()
        assert _titles_in(outbox_file) == ["Alert 0"]

    def test_without_a_topic_the_entry_is_removed(self, monkeypatch, outbox_file, commentary_on):
        _no_llm(monkeypatch)
        monkeypatch.setattr(S, "ALERT_NTFY_TOPIC", "", raising=False)
        self._failing_notify(monkeypatch)
        watch_engine.submit_watch_alerts([_alert(0)], dashboard_url=None)
        _drain()
        assert _titles_in(outbox_file) == []

    def test_a_kept_entry_is_replayed_as_delayed_at_the_next_start(self, monkeypatch, outbox_file, commentary_on):
        _no_llm(monkeypatch)
        monkeypatch.setattr(S, "ALERT_NTFY_TOPIC", "topic", raising=False)
        self._failing_notify(monkeypatch)
        watch_engine.submit_watch_alerts([_alert(0)], dashboard_url=None)
        _drain()
        sent: List[str] = []
        import alerting

        monkeypatch.setattr(alerting, "notify", lambda title, message, priority="default": sent.append(title))
        counts = watch_engine.replay_watch_alert_outbox()
        assert counts["replayed"] == 1 and _titles_in(outbox_file) == []
        assert len(sent) == 1 and "Delayed" in sent[0] and "Alert 0" in sent[0]


class TestBatchReview29HourlyRetry:
    """br004 follow-on (operator 2026-12-18): this process's failed pushes are
    retried once per cycle as [Delayed], not only at the next daemon start."""

    @pytest.fixture(autouse=True)
    def _topic(self, monkeypatch):
        monkeypatch.setattr(S, "ALERT_NTFY_TOPIC", "topic", raising=False)

    def _fail_then(self, monkeypatch, outcomes: List[Any]) -> List[str]:
        """notify answers from ``outcomes`` in order (False/True or an Exception), then True."""
        import alerting

        titles: List[str] = []
        seq = list(outcomes)

        def _notify(title, message, priority="default"):
            titles.append(f"{title}|{message.splitlines()[0]}")
            out = seq.pop(0) if seq else True
            if isinstance(out, Exception):
                raise out
            return out

        monkeypatch.setattr(alerting, "notify", _notify)
        return titles

    def _fail_once_and_keep(self, monkeypatch, n=1, more_failures=()):
        _no_llm(monkeypatch)
        titles = self._fail_then(monkeypatch, [False] * n + list(more_failures))
        watch_engine.submit_watch_alerts([_alert(i) for i in range(n)], dashboard_url=None)
        _drain()
        return titles

    def test_the_next_cycle_sends_it_as_delayed_and_clears_it(self, monkeypatch, outbox_file, commentary_on):
        titles = self._fail_once_and_keep(monkeypatch)
        assert _titles_in(outbox_file) == ["Alert 0"]
        watch_engine.retry_kept_watch_alerts()
        _drain()
        assert titles[-1].startswith("[Delayed] Alert 0|(Delayed: queued ")
        assert "the first push failed" in titles[-1]
        assert _titles_in(outbox_file) == []
        watch_engine.retry_kept_watch_alerts()  # nothing kept any more: no push
        _drain()
        assert len(titles) == 2

    def test_a_retry_that_fails_again_stays_for_the_next_cycle(self, monkeypatch, outbox_file, commentary_on):
        titles = self._fail_once_and_keep(monkeypatch, more_failures=[RuntimeError("ntfy down")])
        watch_engine.retry_kept_watch_alerts()
        _drain()
        assert _titles_in(outbox_file) == ["Alert 0"]
        watch_engine.retry_kept_watch_alerts()
        _drain()
        assert _titles_in(outbox_file) == [] and len(titles) == 3

    def test_an_expired_failure_is_dropped_not_sent(self, monkeypatch, outbox_file, commentary_on, caplog):
        titles = self._fail_once_and_keep(monkeypatch)
        monkeypatch.setattr(S, "WATCH_ALERT_OUTBOX_MAX_AGE_HOURS", 0.0)
        with caplog.at_level("WARNING", logger=watch_engine.logger.name):
            watch_engine.retry_kept_watch_alerts()
            _drain()
        assert len(titles) == 1  # only the original failed push
        assert _titles_in(outbox_file) == []
        assert any("dropped, never delivered" in r.getMessage() for r in caplog.records)

    def test_no_topic_at_retry_time_drops_them(self, monkeypatch, outbox_file, commentary_on):
        titles = self._fail_once_and_keep(monkeypatch)
        monkeypatch.setattr(S, "ALERT_NTFY_TOPIC", "", raising=False)
        watch_engine.retry_kept_watch_alerts()
        _drain()
        assert len(titles) == 1 and _titles_in(outbox_file) == []

    def test_another_processes_entries_are_never_touched(self, monkeypatch, outbox_file, commentary_on):
        _seed(outbox_file, [_entry(9)])  # written by some other process
        titles = self._fail_once_and_keep(monkeypatch)
        watch_engine.retry_kept_watch_alerts()
        _drain()
        assert [t.split("|")[0] for t in titles] == ["Alert 0", "[Delayed] Alert 0"]
        assert _titles_in(outbox_file) == ["Alert 9"]

    def test_nothing_kept_queues_nothing(self, monkeypatch, pushes, outbox_file, commentary_on):
        _no_llm(monkeypatch)
        watch_engine.submit_watch_alerts([_alert(0)], dashboard_url=None)
        _drain()
        d = watch_engine._DISPATCHER
        before = d._queue.qsize()
        watch_engine.retry_kept_watch_alerts()
        assert d._queue.qsize() == before and len(pushes) == 1

    def test_retry_with_no_dispatcher_is_a_noop(self, monkeypatch):
        monkeypatch.setattr(watch_engine, "_DISPATCHER", None)
        watch_engine.retry_kept_watch_alerts()  # never raises


class TestBatchReview29RetryHookInTheCycle:
    """The symbol-watch step asks for the retry every cycle, quiet or not, and
    only after its queue-ownership check."""

    def _quiet_cycle(self, monkeypatch):
        monkeypatch.setattr(watch_engine, "load_watch_rules", lambda f: [])
        monkeypatch.setattr(watch_engine, "load_watch_state", lambda p: None)
        monkeypatch.setattr(watch_engine, "evaluate_watch_rules", lambda r, recs, st: ([], None))
        monkeypatch.setattr(watch_engine, "save_watch_state", lambda st, p: None)
        calls: List[int] = []
        monkeypatch.setattr(watch_engine, "retry_kept_watch_alerts", lambda: calls.append(1))
        return calls

    def test_a_quiet_cycle_still_asks_for_the_retry(self, monkeypatch):
        from pipeline import agentic_queue

        calls = self._quiet_cycle(monkeypatch)
        agentic_queue.run_watch_engine([], rules_file=None, state_path=None, dashboard_url=None, owner_token=None)
        assert calls == [1]

    def test_a_cycle_that_lost_the_queue_does_not_retry(self, monkeypatch):
        from pipeline import agentic_queue

        calls = self._quiet_cycle(monkeypatch)
        monkeypatch.setattr(agentic_queue, "is_current_queue_writer", lambda token: False)
        out = agentic_queue.run_watch_engine(
            [], rules_file=None, state_path=None, dashboard_url=None, owner_token="stale"
        )
        assert out is None and calls == []


class TestBatchReview30KeepFailedSyncPushes:
    """br008: the synchronous ``dispatch_watch_alerts`` path keeps a failed push
    (topic configured) in the outbox and the dispatcher's kept set, like the
    background path; a later retry sends it as [Delayed]."""

    @staticmethod
    def _notify(monkeypatch, outcomes: List[Any]) -> List[str]:
        import alerting

        titles: List[str] = []
        seq = list(outcomes)

        def _n(title, message, priority="default"):
            titles.append(title)
            out = seq.pop(0) if seq else True
            if isinstance(out, Exception):
                raise out
            return out

        monkeypatch.setattr(alerting, "notify", _n)
        return titles

    def test_a_failed_sync_push_is_kept_and_retried_as_delayed(self, monkeypatch, outbox_file):
        _no_llm(monkeypatch)
        monkeypatch.setattr(S, "ALERT_NTFY_TOPIC", "topic", raising=False)
        titles = self._notify(monkeypatch, [False])
        watch_engine.dispatch_watch_alerts([_alert(0)])
        assert _titles_in(outbox_file) == ["Alert 0"]
        assert len(watch_engine._get_dispatcher()._kept) == 1
        watch_engine.retry_kept_watch_alerts()
        _drain()
        assert titles[-1].startswith("[Delayed] Alert 0") and len(titles) == 2
        assert _titles_in(outbox_file) == []
        assert watch_engine._get_dispatcher()._kept == {}

    def test_a_raising_sync_push_is_kept_too(self, monkeypatch, outbox_file):
        _no_llm(monkeypatch)
        monkeypatch.setattr(S, "ALERT_NTFY_TOPIC", "topic", raising=False)
        self._notify(monkeypatch, [RuntimeError("ntfy down")])
        watch_engine.dispatch_watch_alerts([_alert(0)])
        assert _titles_in(outbox_file) == ["Alert 0"]
        assert len(watch_engine._get_dispatcher()._kept) == 1

    def test_without_a_topic_nothing_is_kept(self, monkeypatch, outbox_file):
        _no_llm(monkeypatch)
        monkeypatch.setattr(S, "ALERT_NTFY_TOPIC", "", raising=False)
        self._notify(monkeypatch, [False])
        watch_engine.dispatch_watch_alerts([_alert(0)])
        assert _titles_in(outbox_file) == []
        assert watch_engine._get_dispatcher()._kept == {}

    def test_a_successful_sync_push_keeps_nothing(self, monkeypatch, outbox_file):
        _no_llm(monkeypatch)
        monkeypatch.setattr(S, "ALERT_NTFY_TOPIC", "topic", raising=False)
        self._notify(monkeypatch, [True])
        watch_engine.dispatch_watch_alerts([_alert(0)])
        assert _titles_in(outbox_file) == []
        assert watch_engine._get_dispatcher()._kept == {}
