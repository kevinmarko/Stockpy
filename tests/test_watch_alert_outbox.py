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
        assert counts == {"replayed": 2, "expired": 0, "malformed": 0}
        assert [r["title"] for r in replayed] == ["Alert 1", "Alert 2"]
        assert all(r["message"].startswith("(Delayed: queued ") for r in replayed)
        assert all(" ET) " not in r["message"] and " before a daemon restart)\n" in r["message"] for r in replayed)
        assert replayed[0]["message"].endswith("\ntemplate 1")
        assert len(calls) == llm_calls_before  # template text only: no LLM at startup
        assert not outbox_file.exists()
        gate.set()
        _drain()

    def test_delayed_line_uses_eastern_time(self, monkeypatch, pushes, outbox_file):
        _seed(outbox_file, [_entry(0, queued_at="2026-12-10T15:30:00+00:00")])
        watch_engine.replay_watch_alert_outbox()
        assert pushes[0]["message"].startswith("(Delayed: queued 2026-12-10 10:30 ET before a daemon restart)\n")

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
        assert counts == {"replayed": 1, "expired": 1, "malformed": 0}
        assert [p["title"] for p in pushes] == ["Alert 1"]
        assert not outbox_file.exists()
        text = caplog.text
        assert "SYM0" in text and "action_change" in text  # the drop is named
        assert "Watch alert outbox: replayed 1, expired 1, malformed 0" in text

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
        assert counts == {"replayed": 1, "expired": 0, "malformed": 2}
        assert [p["title"] for p in pushes] == ["Alert 1"]
        assert "malformed" in caplog.text
        assert not outbox_file.exists()

    def test_corrupt_file_is_kept_aside_and_replay_returns_zeros(self, pushes, outbox_file, out_dir, caplog):
        outbox_file.write_text("{not json")
        with caplog.at_level("WARNING", logger="watch_engine"):
            counts = watch_engine.replay_watch_alert_outbox()
        assert counts == {"replayed": 0, "expired": 0, "malformed": 0}
        assert pushes == []
        assert not outbox_file.exists()
        kept = list(out_dir.glob("watch_alert_outbox.json.corrupt-*"))
        assert len(kept) == 1 and kept[0].read_text() == "{not json"
        assert str(outbox_file) in caplog.text

    def test_missing_outbox_is_a_noop_and_creates_no_file(self, pushes, outbox_file, out_dir):
        assert watch_engine.replay_watch_alert_outbox() == {"replayed": 0, "expired": 0, "malformed": 0}
        assert not outbox_file.exists()
        assert list(out_dir.iterdir()) == []

    def test_replay_never_raises(self, monkeypatch):
        monkeypatch.setattr(watch_engine, "_outbox_load", lambda: (_ for _ in ()).throw(RuntimeError("boom")))
        assert watch_engine.replay_watch_alert_outbox() == {"replayed": 0, "expired": 0, "malformed": 0}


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


class TestDaemonStartup:
    def test_run_forever_replays_the_outbox_in_a_named_thread_before_the_first_cycle(self):
        src = (REPO / "desktop" / "orchestrator_daemon.py").read_text()
        assert "replay_watch_alert_outbox" in src
        assert 'name="WatchAlertOutboxReplay"' in src
        replay_at = src.index("replay_watch_alert_outbox()")
        start_at = src.index("        daemon.start()")
        assert replay_at < start_at, "replay must be launched before the daemon can run a cycle"
