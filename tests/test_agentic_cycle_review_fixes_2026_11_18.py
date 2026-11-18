"""Review fixes (2026-11-18) for execution/agentic_cycle.py.

1. Concurrent cycles: the gate skips (``cycle_in_progress``) while another
   run's ``cycle.json`` says ``running`` (zombies past the launch timeout +
   margin are ignored, never rewritten); a manual ``begin`` holds
   ``cycle.lock`` around gate + start.
2. ``verify_queue`` re-reads the global kill switch and the settings mode,
   and reports the soft halt.
3. ``fail_cycle`` never demotes a completed/failed cycle (no rewrite, no log
   line, no push); a double ``finish`` reports the error without demoting.
4. A ``pending`` approval counts as handled only while recent.
5. ``handled_intent_keys`` reads through ``receipts_store``'s checked readers
   and returns None (never skip) when either file is unreadable.

Fully offline: no claude CLI, no Robinhood, no network.
"""
from __future__ import annotations

import contextlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

from execution import agentic_cycle as ac
from execution import receipts_store as rs

# 10:10 ET on a Tuesday: inside regular hours, far from the close.
NOW = datetime(2026, 11, 10, 15, 10, tzinfo=timezone.utc)
GEN = "2026-11-10T15:00:00+00:00"
RUN_ID = "20261110T150000Z"
OTHER_GEN = "2026-11-10T14:30:00+00:00"
OTHER_RUN_ID = "20261110T143000Z"


def queue(mode="live", gen=GEN, **over):
    q = {"mode": mode, "generated_at": gen, "kill_switch_active": False, "intents": [
        {"client_order_id": "c-T", "symbol": "T", "side": "buy", "conviction": 0.9,
         "target_notional": 25.0, "allow_place": True, "gate_allowed": True, "gate_reasons": []},
    ]}
    q.update(over)
    return q


def run_gate(q=None, **kw):
    args = dict(now=NOW, settings_mode="live", kill_switch_active=False, market_open=True)
    args.update(kw)
    return ac.gate(queue() if q is None else q, **args)


def write_live(out: Path, q) -> bytes:
    out.mkdir(parents=True, exist_ok=True)
    raw = json.dumps(q, indent=1).encode("utf-8")
    (out / "execution_queue.json").write_bytes(raw)
    return raw


@contextlib.contextmanager
def live_state(mode="live", kill=False, market=True):
    from settings import settings
    with mock.patch.object(settings, "ROBINHOOD_EXECUTION_MODE", mode), \
            mock.patch("execution.kill_switch.GlobalKillSwitch.is_active", return_value=kill), \
            mock.patch("shared.market_hours.is_us_market_open_now", return_value=market):
        yield


def start_other(out: Path, *, started: datetime, run_id=OTHER_RUN_ID, gen=OTHER_GEN, mode="live"):
    """A cycle for an OLDER queue, left ``running`` (e.g. a manual /rh-agentic-cycle)."""
    return ac.start_cycle(ac.GateResult(True, None, run_id=run_id, mode=mode), queue(gen=gen),
                          now=started, output_dir=out)


def evaluate(out: Path, now=NOW):
    with live_state():
        return ac.evaluate_gate(out, now=now)


# ---------------------------------------------------------------------------
# 1. Concurrent cycles
# ---------------------------------------------------------------------------

class TestGateRunningInput:
    def test_other_running_cycle_skips_in_progress(self):
        g = run_gate(running_run_id=OTHER_RUN_ID)
        assert not g.run and g.reason == ac.SKIP_IN_PROGRESS == "cycle_in_progress"
        assert g.running_run_id == OTHER_RUN_ID and g.run_id == RUN_ID

    def test_none_runs(self):
        g = run_gate(running_run_id=None)
        assert g.run and g.running_run_id is None

    def test_same_run_id_is_not_another_cycle(self):
        assert run_gate(running_run_id=RUN_ID).run

    def test_already_handled_reported_before_in_progress(self):
        g = run_gate(running_run_id=OTHER_RUN_ID, existing_cycle={"status": "running"})
        assert g.reason == ac.SKIP_ALREADY_HANDLED

    def test_cheap_skips_still_come_first(self):
        assert run_gate(running_run_id=OTHER_RUN_ID, settings_mode="off").reason == ac.SKIP_MODE_OFF
        assert run_gate(running_run_id=OTHER_RUN_ID, market_open=False).reason == ac.SKIP_MARKET_CLOSED

    def test_in_progress_reported_in_to_dict(self):
        assert run_gate(running_run_id=OTHER_RUN_ID).to_dict()["running_run_id"] == OTHER_RUN_ID


class TestEvaluateGateRunningScan:
    def test_other_running_cycle_blocks(self, tmp_path):
        write_live(tmp_path, queue())
        start_other(tmp_path, started=NOW - timedelta(minutes=5))
        g = evaluate(tmp_path)
        assert g.reason == ac.SKIP_IN_PROGRESS and g.running_run_id == OTHER_RUN_ID

    @pytest.mark.parametrize("status", ["completed", "failed"])
    def test_ended_cycles_do_not_block(self, tmp_path, status):
        write_live(tmp_path, queue())
        start_other(tmp_path, started=NOW - timedelta(minutes=5))
        path = ac.cycle_path(OTHER_RUN_ID, tmp_path)
        state = json.loads(path.read_text())
        state["status"] = status
        path.write_text(json.dumps(state))
        assert evaluate(tmp_path).run

    def test_zombie_running_cycle_is_ignored_and_left_unchanged(self, tmp_path, caplog):
        write_live(tmp_path, queue())
        too_old = timedelta(seconds=ac.LAUNCH_TIMEOUT_SECONDS + ac.RUNNING_CYCLE_ZOMBIE_MARGIN_SECONDS + 60)
        start_other(tmp_path, started=NOW - too_old, run_id="20261110T120000Z",
                    gen="2026-11-10T12:00:00+00:00")
        before = ac.cycle_path("20261110T120000Z", tmp_path).read_bytes()
        with caplog.at_level("WARNING", logger="execution.agentic_cycle"):
            g = evaluate(tmp_path)
        assert g.run, g
        assert "zombie" in caplog.text
        assert ac.cycle_path("20261110T120000Z", tmp_path).read_bytes() == before

    def test_running_just_inside_the_zombie_window_still_blocks(self, tmp_path):
        write_live(tmp_path, queue())
        inside = timedelta(seconds=ac.LAUNCH_TIMEOUT_SECONDS + ac.RUNNING_CYCLE_ZOMBIE_MARGIN_SECONDS - 60)
        start_other(tmp_path, started=NOW - inside, run_id="20261110T130000Z",
                    gen="2026-11-10T13:00:00+00:00")
        assert evaluate(tmp_path).reason == ac.SKIP_IN_PROGRESS

    def test_zombie_constants(self):
        assert ac.RUNNING_CYCLE_ZOMBIE_MARGIN_SECONDS == 15 * 60
        assert ac.RUNNING_CYCLE_SCAN_MAX >= 10

    def test_unreadable_recent_cycle_json_fails_closed(self, tmp_path):
        write_live(tmp_path, queue())
        d = tmp_path / "agentic" / OTHER_RUN_ID
        d.mkdir(parents=True)
        (d / ac.CYCLE_FILENAME).write_text("{not json")
        assert evaluate(tmp_path).reason == ac.SKIP_STATE_UNAVAILABLE

    def test_unreadable_ancient_cycle_json_is_ignored(self, tmp_path):
        write_live(tmp_path, queue())
        d = tmp_path / "agentic" / "20261109T150000Z"   # a day old: past any live cycle
        d.mkdir(parents=True)
        (d / ac.CYCLE_FILENAME).write_text("{not json")
        assert evaluate(tmp_path).run

    def test_folders_without_cycle_json_and_other_names_ignored(self, tmp_path):
        write_live(tmp_path, queue())
        (tmp_path / "agentic" / "20261110T145000Z").mkdir(parents=True)   # preflight-only folder
        (tmp_path / "agentic" / "inputs").mkdir()
        (tmp_path / "agentic" / "review").mkdir()
        assert evaluate(tmp_path).run

    def test_this_queues_own_running_cycle_is_already_handled(self, tmp_path):
        write_live(tmp_path, queue())
        ac.start_cycle(ac.GateResult(True, None, run_id=RUN_ID, mode="live"), queue(), now=NOW,
                       output_dir=tmp_path)
        assert evaluate(tmp_path).reason == ac.SKIP_ALREADY_HANDLED

    def test_running_cycle_id_helper(self, tmp_path):
        assert ac.running_cycle_id(tmp_path, now=NOW) is None      # no agentic/ folder
        start_other(tmp_path, started=NOW - timedelta(minutes=1))
        assert ac.running_cycle_id(tmp_path, now=NOW) == OTHER_RUN_ID
        assert ac.running_cycle_id(tmp_path, now=NOW, exclude_run_id=OTHER_RUN_ID) is None

    def test_unlistable_agentic_dir_fails_closed(self, tmp_path):
        write_live(tmp_path, queue())
        (tmp_path / "agentic").mkdir()
        with mock.patch.object(Path, "iterdir", side_effect=PermissionError("denied")):
            assert evaluate(tmp_path).reason == ac.SKIP_STATE_UNAVAILABLE

    def test_launch_skips_while_a_manual_cycle_runs(self, tmp_path, capsys):
        """The reported bug: a manual cycle is running (lock released after its
        begin); the daemon writes a new queue; the timer's launch must not start
        a second cycle."""
        start_other(tmp_path, started=NOW - timedelta(minutes=3))
        write_live(tmp_path, queue())
        runner = mock.Mock()
        real = ac.evaluate_gate
        with live_state(), mock.patch.object(ac, "evaluate_gate",
                                             side_effect=lambda o, **kw: real(o, **{**kw, "now": NOW})):
            assert ac.launch(output_dir=tmp_path, runner=runner) == ac.EXIT_SKIP
        runner.assert_not_called()
        out = json.loads(capsys.readouterr().out)
        assert out["reason"] == ac.SKIP_IN_PROGRESS and out["running_run_id"] == OTHER_RUN_ID


class TestManualBeginHoldsTheLock:
    def _begin(self, out: Path, *extra):
        real = ac.evaluate_gate
        with live_state(), mock.patch.object(ac, "evaluate_gate",
                                             side_effect=lambda o, **kw: real(o, now=NOW, **kw)):
            return ac.main(["--output-dir", str(out), "begin", *extra])

    def test_manual_begin_while_lock_held_skips_and_writes_nothing(self, tmp_path, capsys):
        write_live(tmp_path, queue())
        with ac.cycle_lock(tmp_path) as held:
            assert held
            assert self._begin(tmp_path) == ac.EXIT_SKIP
        assert json.loads(capsys.readouterr().out)["reason"] == ac.SKIP_IN_PROGRESS
        assert ac.read_cycle(RUN_ID, tmp_path) is None

    def test_manual_begin_holds_the_lock_during_gate_and_start(self, tmp_path, capsys):
        write_live(tmp_path, queue())
        seen = {}
        real_start = ac.start_cycle

        def spy_start(*a, **kw):
            seen["lock_free_during_start"] = ac.lock_is_free(tmp_path)
            return real_start(*a, **kw)

        with mock.patch.object(ac, "start_cycle", side_effect=spy_start):
            assert self._begin(tmp_path) == ac.EXIT_RUN
        assert seen == {"lock_free_during_start": False}
        assert ac.lock_is_free(tmp_path) is True          # released once begin returns
        assert ac.read_cycle(RUN_ID, tmp_path)["status"] == "running"

    def test_second_manual_begin_for_a_newer_queue_sees_the_running_one(self, tmp_path, capsys):
        write_live(tmp_path, queue())
        assert self._begin(tmp_path) == ac.EXIT_RUN
        newer = "2026-11-10T15:05:00+00:00"
        write_live(tmp_path, queue(gen=newer))
        capsys.readouterr()
        assert self._begin(tmp_path) == ac.EXIT_SKIP
        out = json.loads(capsys.readouterr().out)
        assert out["reason"] == ac.SKIP_IN_PROGRESS and out["running_run_id"] == RUN_ID

    def test_launched_begin_does_not_take_the_lock(self, tmp_path, capsys):
        """`begin --launched` runs under `launch`, which holds the flock: the
        child must not try to take it (it would fail and skip)."""
        write_live(tmp_path, queue())
        with ac.cycle_lock(tmp_path) as held:
            assert held
            assert self._begin(tmp_path, "--launched") == ac.EXIT_RUN
        assert ac.read_cycle(RUN_ID, tmp_path)["launched_by"] == "timer"


# ---------------------------------------------------------------------------
# 2. verify-queue re-checks
# ---------------------------------------------------------------------------

class TestVerifyQueueRechecks:
    def _start(self, out: Path, mode="live"):
        q = queue()
        raw = write_live(out, q)
        ac.start_cycle(ac.GateResult(True, None, run_id=RUN_ID, mode=mode), q, now=NOW,
                       output_dir=out, raw=raw)

    def _verify(self, out: Path, settings_mode="live"):
        from settings import settings
        with mock.patch.object(settings, "ROBINHOOD_EXECUTION_MODE", settings_mode):
            return ac.verify_queue(RUN_ID, out)

    def test_ok_reports_the_new_fields(self, tmp_path):
        self._start(tmp_path)
        res = self._verify(tmp_path)
        assert res["ok"] and res["reason"] is None
        assert res["cycle_mode"] == "live" and res["settings_mode"] == "live"
        assert res["kill_switch_active"] is False and res["soft_halt_active"] is False

    def test_kill_switch_file_refuses(self, tmp_path):
        self._start(tmp_path)
        (tmp_path / "KILL_SWITCH").write_text("operator stop")
        res = self._verify(tmp_path)
        assert not res["ok"] and res["reason"] == ac.VERIFY_KILL_SWITCH_ACTIVE == "kill_switch_active"
        assert res["kill_switch_active"] is True
        assert ac.main(["--output-dir", str(tmp_path), "verify-queue", RUN_ID]) == ac.EXIT_ERROR

    def test_kill_switch_unreadable_refuses(self, tmp_path):
        self._start(tmp_path)
        with mock.patch("execution.kill_switch.GlobalKillSwitch.is_active", side_effect=OSError("io")):
            res = self._verify(tmp_path)
        assert not res["ok"] and res["reason"] == ac.VERIFY_KILL_SWITCH_UNREADABLE

    @pytest.mark.parametrize("cycle_mode, settings_mode, ok", [
        ("live", "live", True),
        ("live", "review", False),
        ("live", "off", False),
        ("review", "review", True),
        ("review", "live", True),
        ("review", "off", False),
        ("live", " LIVE ", True),      # normalised
    ])
    def test_settings_mode_must_still_allow_the_cycle_mode(self, tmp_path, cycle_mode, settings_mode, ok):
        self._start(tmp_path, mode=cycle_mode)
        res = self._verify(tmp_path, settings_mode)
        assert res["ok"] is ok
        if not ok:
            assert res["reason"] == ac.VERIFY_SETTINGS_MODE_DOWNGRADED == "settings_mode_downgraded"

    def test_settings_unreadable_refuses(self, tmp_path):
        self._start(tmp_path)

        class _Broken:
            @property
            def ROBINHOOD_EXECUTION_MODE(self):
                raise RuntimeError("settings broken")

        with mock.patch("settings.settings", _Broken()):
            res = ac.verify_queue(RUN_ID, tmp_path)
        assert not res["ok"] and res["reason"] == ac.VERIFY_SETTINGS_UNREADABLE == "settings_unreadable"

    def test_cycle_without_a_mode_refuses(self, tmp_path):
        self._start(tmp_path)
        path = ac.cycle_path(RUN_ID, tmp_path)
        state = json.loads(path.read_text())
        state["mode"] = None
        path.write_text(json.dumps(state))
        res = self._verify(tmp_path)
        assert not res["ok"] and res["reason"] == ac.VERIFY_CYCLE_MODE_UNKNOWN

    def test_soft_halt_reported_but_not_a_refusal(self, tmp_path):
        self._start(tmp_path)
        (tmp_path / "SOFT_HALT").write_text("drawdown")
        res = self._verify(tmp_path)
        assert res["ok"] and res["soft_halt_active"] is True

    def test_soft_halt_unreadable_reports_true(self, tmp_path):
        self._start(tmp_path)
        with mock.patch("execution.kill_switch.GlobalKillSwitch.is_soft_halt_active",
                        side_effect=OSError("io")):
            res = self._verify(tmp_path)
        assert res["ok"] and res["soft_halt_active"] is True

    def test_snapshot_reasons_still_come_first(self, tmp_path):
        self._start(tmp_path)
        (tmp_path / "KILL_SWITCH").write_text("x")
        ac.queue_snapshot_path(RUN_ID, tmp_path).unlink()
        assert self._verify(tmp_path, "off")["reason"] == "snapshot_unreadable"

    def test_kill_switch_uses_the_given_output_dir(self, tmp_path):
        """Isolated: a sentinel elsewhere (the canonical OUTPUT_DIR) is not read
        when an output_dir is passed."""
        self._start(tmp_path)
        other = tmp_path / "elsewhere"
        other.mkdir()
        (other / "KILL_SWITCH").write_text("x")
        assert self._verify(tmp_path)["ok"]


# ---------------------------------------------------------------------------
# 3. fail_cycle never demotes an ended cycle
# ---------------------------------------------------------------------------

def _completed(out: Path):
    ac.start_cycle(ac.GateResult(True, None, run_id=RUN_ID, mode="live"), queue(), now=NOW, output_dir=out)
    for s in ac.STAGES:
        ac.record_stage(RUN_ID, s, "started", output_dir=out)
        ac.record_stage(RUN_ID, s, "completed", output_dir=out)
    ac.finish_cycle(RUN_ID, output_dir=out)


def _log_lines(out: Path):
    path = out / "agentic" / ac.CYCLE_LOG_FILENAME
    return path.read_text().splitlines() if path.exists() else []


class TestFailCycleNeverDemotes:
    def test_completed_cycle_is_a_no_op_without_push(self, tmp_path, caplog):
        _completed(tmp_path)
        before = ac.cycle_path(RUN_ID, tmp_path).read_bytes()
        n_log = len(_log_lines(tmp_path))
        notifier = mock.Mock(return_value=True)
        with caplog.at_level("WARNING", logger="execution.agentic_cycle"):
            state = ac.fail_cycle(RUN_ID, None, "late error", output_dir=tmp_path, notifier=notifier)
        assert state["status"] == "completed"
        notifier.assert_not_called()
        assert ac.cycle_path(RUN_ID, tmp_path).read_bytes() == before
        assert len(_log_lines(tmp_path)) == n_log
        assert "already completed" in caplog.text

    def test_failed_cycle_is_not_failed_again(self, tmp_path):
        ac.start_cycle(ac.GateResult(True, None, run_id=RUN_ID, mode="live"), queue(), now=NOW,
                       output_dir=tmp_path)
        first = mock.Mock(return_value=True)
        ac.fail_cycle(RUN_ID, "risk", "first", output_dir=tmp_path, notifier=first)
        first.assert_called_once()
        before = ac.cycle_path(RUN_ID, tmp_path).read_bytes()
        n_log = len(_log_lines(tmp_path))
        second = mock.Mock(return_value=True)
        state = ac.fail_cycle(RUN_ID, "trader", "second", output_dir=tmp_path, notifier=second)
        second.assert_not_called()
        assert state["reason"] == "first" and state["failed_stage"] == "risk"
        assert ac.cycle_path(RUN_ID, tmp_path).read_bytes() == before
        assert len(_log_lines(tmp_path)) == n_log

    def test_running_cycle_still_fails_and_pushes(self, tmp_path):
        ac.start_cycle(ac.GateResult(True, None, run_id=RUN_ID, mode="live"), queue(), now=NOW,
                       output_dir=tmp_path)
        notifier = mock.Mock(return_value=True)
        state = ac.fail_cycle(RUN_ID, None, "risk crashed", output_dir=tmp_path, notifier=notifier)
        assert state["status"] == "failed"
        notifier.assert_called_once()
        assert json.loads(_log_lines(tmp_path)[-1])["status"] == "failed"

    def test_missing_cycle_json_still_recorded(self, tmp_path):
        notifier = mock.Mock(return_value=True)
        state = ac.fail_cycle(RUN_ID, "launch", "no cli", output_dir=tmp_path, notifier=notifier)
        assert state["status"] == "failed" and ac.read_cycle(RUN_ID, tmp_path)["status"] == "failed"
        notifier.assert_called_once()

    def test_double_finish_reports_without_demoting(self, tmp_path, capsys):
        _completed(tmp_path)
        before = ac.cycle_path(RUN_ID, tmp_path).read_bytes()
        n_log = len(_log_lines(tmp_path))
        notifier = mock.Mock(return_value=True)
        with mock.patch.object(ac, "_default_notifier", return_value=notifier):
            assert ac.main(["--output-dir", str(tmp_path), "finish", RUN_ID, "--notify"]) == ac.EXIT_ERROR
        out = json.loads(capsys.readouterr().out)
        assert "not running" in out["error"] and out["status"] == "completed"
        notifier.assert_not_called()
        assert ac.cycle_path(RUN_ID, tmp_path).read_bytes() == before
        assert len(_log_lines(tmp_path)) == n_log

    def test_fail_command_on_completed_cycle_leaves_it(self, tmp_path, capsys):
        _completed(tmp_path)
        notifier = mock.Mock(return_value=True)
        with mock.patch.object(ac, "_default_notifier", return_value=notifier):
            ac.main(["--output-dir", str(tmp_path), "fail", RUN_ID, "trader", "--reason", "late"])
        assert json.loads(capsys.readouterr().out)["status"] == "completed"
        assert ac.read_cycle(RUN_ID, tmp_path)["status"] == "completed"
        notifier.assert_not_called()


# ---------------------------------------------------------------------------
# 4. same-day stale pending
# ---------------------------------------------------------------------------

class TestPendingMaxAge:
    def _pending(self, out: Path, ts: str, aid="a1"):
        rs.append_approval_event({"approval_id": aid, "state": "pending", "symbol": "T", "side": "buy",
                                  "ts": ts}, out)

    def test_constant(self):
        assert ac.PENDING_HANDLED_MAX_AGE_MINUTES == 60

    def test_recent_pending_is_handled(self, tmp_path):
        self._pending(tmp_path, (NOW - timedelta(minutes=59)).isoformat())
        assert ac.handled_intent_keys(tmp_path, now=NOW) == {("T", "buy")}

    def test_pending_older_than_the_cap_is_not_handled(self, tmp_path):
        self._pending(tmp_path, (NOW - timedelta(minutes=61)).isoformat())
        assert ac.handled_intent_keys(tmp_path, now=NOW) == set()

    def test_old_same_day_pending_lets_the_gate_run(self, tmp_path):
        write_live(tmp_path, queue())
        self._pending(tmp_path, "2026-11-10T13:00:00+00:00")     # same UTC day, 130 min old
        assert evaluate(tmp_path).run

    def test_recent_pending_still_skips_the_gate(self, tmp_path):
        write_live(tmp_path, queue())
        self._pending(tmp_path, "2026-11-10T14:40:00+00:00")     # 30 min old
        assert evaluate(tmp_path).reason == ac.SKIP_ALL_INTENTS_HANDLED

    def test_recent_but_previous_utc_day_is_not_handled(self, tmp_path):
        now = datetime(2026, 11, 11, 0, 10, tzinfo=timezone.utc)
        self._pending(tmp_path, "2026-11-10T23:50:00+00:00")     # 20 min old, yesterday
        assert ac.handled_intent_keys(tmp_path, now=now) == set()

    def test_placed_ledger_rule_unchanged(self, tmp_path):
        rs.append_placed({"symbol": "T", "side": "buy", "ts": "2026-11-10T09:00:00+00:00"}, tmp_path)
        assert ac.handled_intent_keys(tmp_path, now=NOW) == {("T", "buy")}


# ---------------------------------------------------------------------------
# 5. unreadable ledger / approval log → unknown (never skip)
# ---------------------------------------------------------------------------

class TestCheckedReads:
    def test_unreadable_placed_ledger_is_unknown(self, tmp_path):
        rs.append_placed({"symbol": "T", "side": "buy", "ts": "2026-11-10T14:00:00+00:00"}, tmp_path)
        with mock.patch("execution.receipts_store.read_placed_ledger_checked", create=True,
                        return_value=([], "PermissionError: denied")):
            assert ac.handled_intent_keys(tmp_path, now=NOW) is None

    def test_unreadable_approval_log_is_unknown(self, tmp_path):
        self_ts = "2026-11-10T14:50:00+00:00"
        rs.append_approval_event({"approval_id": "a1", "state": "pending", "symbol": "T", "side": "buy",
                                  "ts": self_ts}, tmp_path)
        with mock.patch("execution.receipts_store.read_approval_events_checked", create=True,
                        return_value=([], "IsADirectoryError: x")):
            assert ac.handled_intent_keys(tmp_path, now=NOW) is None

    def test_unknown_never_skips_the_gate(self, tmp_path):
        write_live(tmp_path, queue())
        rs.append_placed({"symbol": "T", "side": "buy", "ts": "2026-11-10T14:00:00+00:00"}, tmp_path)
        assert evaluate(tmp_path).reason == ac.SKIP_ALL_INTENTS_HANDLED
        with mock.patch("execution.receipts_store.read_placed_ledger_checked", create=True,
                        return_value=([], "OSError: io")):
            assert evaluate(tmp_path).run

    def test_real_unreadable_file_is_unknown(self, tmp_path):
        """A ledger path that exists but can't be read (a directory) is an
        error through the checked API, not an empty ledger."""
        if not hasattr(rs, "read_placed_ledger_checked"):
            pytest.skip("receipts_store checked readers not present")
        (tmp_path / rs.PLACED_FILENAME).mkdir()
        assert ac.handled_intent_keys(tmp_path, now=NOW) is None

    def test_absent_files_are_an_honest_empty(self, tmp_path):
        assert ac.handled_intent_keys(tmp_path, now=NOW) == set()

    def test_fallback_to_plain_readers_without_the_checked_api(self, tmp_path):
        rs.append_placed({"symbol": "T", "side": "buy", "ts": "2026-11-10T14:00:00+00:00"}, tmp_path)

        class _Plain:
            make_dedup_key = staticmethod(rs.make_dedup_key)
            read_placed_ledger = staticmethod(rs.read_placed_ledger)
            read_approval_events = staticmethod(rs.read_approval_events)

        recs, err = ac._read_checked(_Plain, "read_placed_ledger_checked", "read_placed_ledger", tmp_path)
        assert err is None and recs and recs[0]["symbol"] == "T"
