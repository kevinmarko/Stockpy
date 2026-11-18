"""Queue-snapshot race tests for execution/agentic_cycle.py.

The daemon rewrites ``OUTPUT_DIR/execution_queue.json`` about hourly while a
cycle can start on a queue up to ~65 min old and run up to 30 min, so the
rewrite can land mid-cycle. ``begin`` therefore snapshots the queue it gated
into ``agentic/<run_id>/execution_queue.json`` and every stage reads that.
These tests simulate the rewrite and check the preflight, ``passed``, the
research validator, the Trader's ``verify-queue`` and the summary all stay on
the snapshot; and that a snapshot that can't be written never starts a cycle.
Fully offline: no claude CLI, no Robinhood, no network.
"""
from __future__ import annotations

import contextlib
import io
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

from execution import agentic_cycle as ac

# 10:10 ET on a Tuesday: inside regular hours, far from the close.
NOW = datetime(2026, 11, 10, 15, 10, tzinfo=timezone.utc)
GEN = "2026-11-10T15:00:00+00:00"
RUN_ID = "20261110T150000Z"
NEW_GEN = "2026-11-10T16:00:00+00:00"
NEW_RUN_ID = "20261110T160000Z"


def queue(gen=GEN, mode="live", **over):
    q = {"mode": mode, "generated_at": gen, "kill_switch_active": False, "intents": [
        {"client_order_id": f"c-T-{gen[11:13]}", "symbol": "T", "side": "buy", "conviction": 0.9,
         "target_notional": 25.0, "allow_place": True, "gate_allowed": True, "gate_reasons": [],
         "context": {"decision_price": 25.0, "sector": "Communication Services"}},
    ]}
    q.update(over)
    return q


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


@pytest.fixture
def settings_live():
    """verify-queue re-reads ``settings.ROBINHOOD_EXECUTION_MODE`` (a live cycle
    needs ``live``); the test default is ``off``."""
    from settings import settings
    with mock.patch.object(settings, "ROBINHOOD_EXECUTION_MODE", "live"):
        yield


def begin(out: Path, now=NOW, capsys=None):
    """`begin --launched` at a fixed clock."""
    real = ac.evaluate_gate
    with live_state(), mock.patch.object(ac, "evaluate_gate",
                                         side_effect=lambda o, **kw: real(o, now=now, **kw)):
        return ac.main(["--output-dir", str(out), "begin", "--launched"])


# ---------------------------------------------------------------------------
# begin writes the snapshot
# ---------------------------------------------------------------------------

class TestBeginSnapshot:
    def test_snapshot_is_the_gated_bytes_and_recorded(self, tmp_path, capsys):
        raw = write_live(tmp_path, queue())
        assert begin(tmp_path) == ac.EXIT_RUN
        out = json.loads(capsys.readouterr().out)
        snap = tmp_path / "agentic" / RUN_ID / "execution_queue.json"
        assert out["run_id"] == RUN_ID and out["queue"] == str(snap)
        assert snap.read_bytes() == raw
        state = ac.read_cycle(RUN_ID, tmp_path)
        rec = state["queue_snapshot"]
        assert rec["sha256"] == ac._sha256(raw) and rec["generated_at"] == GEN == state["queue_generated_at"]
        assert rec["path"] == str(snap)

    def test_rewrite_during_the_gate_never_splits_gate_and_snapshot(self, tmp_path):
        """begin reads the live queue once: a daemon rewrite after that read
        does not change what is snapshotted (or the run it is filed under)."""
        raw = write_live(tmp_path, queue())
        real = ac.evaluate_gate

        def gate_then_daemon_rewrites(o, **kw):
            res = real(o, now=NOW, **kw)
            write_live(tmp_path, queue(gen=NEW_GEN))
            return res
        with live_state(), mock.patch.object(ac, "evaluate_gate", side_effect=gate_then_daemon_rewrites):
            assert ac.main(["--output-dir", str(tmp_path), "begin", "--launched"]) == ac.EXIT_RUN
        assert ac.queue_snapshot_path(RUN_ID, tmp_path).read_bytes() == raw
        assert ac.read_cycle(NEW_RUN_ID, tmp_path) is None

    def test_snapshot_write_failure_never_starts_the_cycle(self, tmp_path, capsys):
        write_live(tmp_path, queue())
        notifier = mock.Mock(return_value=True)
        with mock.patch.object(ac, "_write_bytes_atomic", side_effect=OSError("disk full")), \
                mock.patch.object(ac, "_default_notifier", return_value=notifier):
            assert begin(tmp_path) == ac.EXIT_ERROR
        out = json.loads(capsys.readouterr().out)
        assert "disk full" in out["error"]
        state = ac.read_cycle(RUN_ID, tmp_path)
        # Recorded as a failed start (one alert), never a running cycle...
        assert state["status"] == "failed" and state["failed_stage"] == ac.STAGE_BEGIN
        assert "snapshot" in state["reason"] and "queue_snapshot" not in state
        assert not ac.queue_snapshot_path(RUN_ID, tmp_path).exists()
        notifier.assert_called_once()
        # ...and no stage can be recorded against it.
        with pytest.raises(ValueError):
            ac.record_stage(RUN_ID, "risk", "started", output_dir=tmp_path)
        # The failed record marks the queue handled: no alert every 15 minutes.
        with live_state():
            assert ac.evaluate_gate(tmp_path, now=NOW).reason == ac.SKIP_ALREADY_HANDLED

    def test_start_cycle_raises_and_writes_nothing_on_snapshot_failure(self, tmp_path):
        g = ac.GateResult(True, None, run_id=RUN_ID, mode="live")
        with mock.patch.object(ac, "_write_bytes_atomic", side_effect=PermissionError("ro")):
            with pytest.raises(ac.QueueSnapshotError):
                ac.start_cycle(g, queue(), now=NOW, output_dir=tmp_path)
        assert ac.read_cycle(RUN_ID, tmp_path) is None

    def test_snapshot_read_back_mismatch_refuses(self, tmp_path):
        g = ac.GateResult(True, None, run_id=RUN_ID, mode="live")
        real_write = ac._write_bytes_atomic
        with mock.patch.object(ac, "_write_bytes_atomic",
                               side_effect=lambda p, d: real_write(p, d + b" ")):
            with pytest.raises(ac.QueueSnapshotError, match="different bytes"):
                ac.start_cycle(g, queue(), now=NOW, output_dir=tmp_path)
        assert ac.read_cycle(RUN_ID, tmp_path) is None

    def test_queue_for_another_run_refused(self, tmp_path):
        g = ac.GateResult(True, None, run_id=RUN_ID, mode="live")
        with pytest.raises(ac.QueueSnapshotError, match="is not run"):
            ac.start_cycle(g, queue(gen=NEW_GEN), now=NOW, output_dir=tmp_path)
        assert ac.read_cycle(RUN_ID, tmp_path) is None


# ---------------------------------------------------------------------------
# Daemon rewrite mid-cycle: every stage stays on the snapshot
# ---------------------------------------------------------------------------

def _fixture_inputs(inputs: Path, now: datetime):
    from execution.agentic_dryrun import fixture_inputs
    inputs.mkdir(parents=True, exist_ok=True)
    for name, payload in fixture_inputs("T", side="buy", price=25.0, cash=1000.0, qty=None, now=now).items():
        (inputs / f"{name}.json").write_text(json.dumps(payload))


def _run_preflight(argv):
    from execution import agentic_preflight as ap
    buf = io.StringIO()
    with mock.patch.object(ap, "_market_open_now", return_value=True), \
            mock.patch.object(ap, "_regime_check_enabled", return_value=False), \
            mock.patch("execution.kill_switch.GlobalKillSwitch.is_active", return_value=False), \
            contextlib.redirect_stdout(buf):
        code = ap.main(argv)
    return code, json.loads(buf.getvalue())


@pytest.mark.usefixtures("settings_live")
class TestDaemonRewriteMidCycle:
    def _setup(self, tmp_path, capsys):
        # A fresh queue (real clock: the preflight measures ages against now).
        now = datetime.now(timezone.utc).replace(microsecond=0)
        gen = (now - timedelta(minutes=5)).isoformat()
        run_id = ac.run_id_for_queue({"generated_at": gen})
        raw = write_live(tmp_path, queue(gen=gen))
        g = ac.GateResult(True, None, run_id=run_id, mode="live", n_actionable=1)
        ac.start_cycle(g, queue(gen=gen), now=now, output_dir=tmp_path, launched=True, raw=raw)
        ac.record_stage(run_id, "risk", "started", output_dir=tmp_path)
        # The daemon rewrites the live queue in the middle of the Risk stage.
        new_gen = (now - timedelta(seconds=1)).isoformat()
        write_live(tmp_path, queue(gen=new_gen))
        run_dir = tmp_path / "agentic" / run_id
        _fixture_inputs(run_dir / "inputs", now)
        capsys.readouterr()
        return run_id, gen, new_gen, run_dir

    def _preflight_argv(self, tmp_path, run_dir, *, snapshot=True):
        argv = ["--output-dir", str(tmp_path), "--blackout-days", "2"]
        if snapshot:
            argv += ["--queue", str(run_dir / "execution_queue.json")]
        for n in ("portfolio", "positions", "quotes", "approvals", "open_orders", "earnings"):
            argv += [f"--{n.replace('_', '-')}", str(run_dir / "inputs" / f"{n}.json")]
        return argv

    def test_preflight_pass_validate_verify_and_summary_use_the_snapshot(self, tmp_path, capsys):
        run_id, gen, new_gen, run_dir = self._setup(tmp_path, capsys)
        # Risk Manager: the preflight on the snapshot lands in THIS run.
        code, report = _run_preflight(self._preflight_argv(tmp_path, run_dir))
        assert code == 0 and report["queue_generated_at"] == gen
        assert Path(report["written_to"]) == run_dir / "preflight.json"
        assert not (tmp_path / "agentic" / ac.run_id_for_queue({"generated_at": new_gen})).exists()
        # `passed` (the risk artifact check) succeeds for the old run_id.
        assert ac.main(["--output-dir", str(tmp_path), "passed", run_id]) == ac.EXIT_RUN
        facts = json.loads(capsys.readouterr().out)
        assert facts["passed_client_order_ids"] or facts["run_blockers"] is not None
        ac.record_stage(run_id, "risk", "completed", output_dir=tmp_path)
        # The research validator on the snapshot targets this run's folder.
        from execution import agentic_research as ar
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            ar.main(["validate", "--queue", str(run_dir / "execution_queue.json"),
                     "--output-dir", str(tmp_path)])
        assert json.loads(buf.getvalue())["run_dir"] == str(run_dir)
        # The Trader's identity check passes: the newer live queue just waits.
        res = ac.verify_queue(run_id, tmp_path)
        assert res["ok"] and res["generated_at"] == gen and res["reason"] is None
        assert res["live_queue"]["generated_at"] == new_gen and res["live_queue"]["same_as_snapshot"] is False
        assert ac.main(["--output-dir", str(tmp_path), "verify-queue", run_id]) == ac.EXIT_RUN
        # The summary is built from the snapshot + this run's preflight.
        _, _, sfacts = ac.summary_for_run(run_id, tmp_path)
        assert sfacts["has_preflight"] is True

    def test_without_the_snapshot_the_old_bug_reappears(self, tmp_path, capsys):
        """Documents the race the snapshot fixes: the preflight on the default
        (live) queue files its result under the NEW queue's run, so the old
        run's `passed` has nothing to read."""
        run_id, gen, new_gen, run_dir = self._setup(tmp_path, capsys)
        code, report = _run_preflight(self._preflight_argv(tmp_path, run_dir, snapshot=False))
        assert code == 0 and report["queue_generated_at"] == new_gen
        assert ac.preflight_passed(run_id, tmp_path) is None


# ---------------------------------------------------------------------------
# verify-queue: the Trader's refusal rules
# ---------------------------------------------------------------------------

@pytest.mark.usefixtures("settings_live")
class TestVerifyQueue:
    def _start(self, tmp_path, q=None):
        q = q or queue()
        raw = write_live(tmp_path, q)
        ac.start_cycle(ac.GateResult(True, None, run_id=RUN_ID, mode="live"), q, now=NOW,
                       output_dir=tmp_path, raw=raw)

    def test_unchanged_live_queue_ok(self, tmp_path):
        self._start(tmp_path)
        res = ac.verify_queue(RUN_ID, tmp_path)
        assert res["ok"] and res["live_queue"]["same_as_snapshot"] is True

    def test_live_queue_gone_is_not_a_refusal(self, tmp_path):
        self._start(tmp_path)
        (tmp_path / "execution_queue.json").unlink()
        res = ac.verify_queue(RUN_ID, tmp_path)
        assert res["ok"] and res["live_queue"]["readable"] is False

    def test_tampered_snapshot_refused(self, tmp_path):
        self._start(tmp_path)
        snap = ac.queue_snapshot_path(RUN_ID, tmp_path)
        snap.write_text(json.dumps(dict(queue(), extra=1)))
        res = ac.verify_queue(RUN_ID, tmp_path)
        assert not res["ok"] and res["reason"] == "snapshot_modified"
        assert ac.main(["--output-dir", str(tmp_path), "verify-queue", RUN_ID]) == ac.EXIT_ERROR

    def test_missing_snapshot_refused(self, tmp_path):
        self._start(tmp_path)
        ac.queue_snapshot_path(RUN_ID, tmp_path).unlink()
        assert ac.verify_queue(RUN_ID, tmp_path)["reason"] == "snapshot_unreadable"

    def test_cycle_without_a_snapshot_record_refused(self, tmp_path):
        self._start(tmp_path)
        path = ac.cycle_path(RUN_ID, tmp_path)
        state = json.loads(path.read_text())
        state.pop("queue_snapshot")
        path.write_text(json.dumps(state))
        assert ac.verify_queue(RUN_ID, tmp_path)["reason"] == "no_queue_snapshot"
        assert ac.verify_queue("20991231T000000Z", tmp_path)["reason"] == "no_cycle"

    @pytest.mark.parametrize("over, reason", [
        ({"kill_switch_active": True}, "live_queue_kill_switch_active"),
        ({"mode": "off"}, "live_queue_mode_off"),
    ])
    def test_newer_live_queue_pausing_trading_refuses(self, tmp_path, over, reason):
        self._start(tmp_path)
        write_live(tmp_path, queue(gen=NEW_GEN, **over))
        res = ac.verify_queue(RUN_ID, tmp_path)
        assert not res["ok"] and res["reason"] == reason

    def test_dry_run_queue_refused(self, tmp_path):
        self._start(tmp_path, queue(dry_run=True))
        res = ac.verify_queue(RUN_ID, tmp_path)
        assert not res["ok"] and res["reason"].startswith("dry_run_queue")


class TestSummaryUsesSnapshot:
    def test_summary_reads_the_snapshot_after_a_rewrite(self, tmp_path):
        q = queue()
        raw = write_live(tmp_path, q)
        ac.start_cycle(ac.GateResult(True, None, run_id=RUN_ID, mode="live"), q, now=NOW,
                       output_dir=tmp_path, raw=raw)
        coid = q["intents"][0]["client_order_id"]
        (tmp_path / "agentic" / RUN_ID / "preflight.json").write_text(json.dumps({
            "queue_generated_at": GEN, "run_blockers": [], "verdicts": [
                {"client_order_id": coid, "symbol": "T", "side": "buy", "passed": True, "qty": 1.0,
                 "limit_price": 25.0, "reasons": []}]}))
        write_live(tmp_path, queue(gen=NEW_GEN))
        from execution import receipts_store as rs
        rs.append_placed({"symbol": "T", "side": "buy", "qty": 1, "client_order_id": coid,
                          "ts": NOW.isoformat()}, output_dir=tmp_path)
        title, body, facts = ac.summary_for_run(RUN_ID, tmp_path)
        assert facts["has_preflight"] and facts["n_placed"] == 1
        assert title.startswith("1 trade awaiting")


# ---------------------------------------------------------------------------
# launch follows the run the coordinator actually started
# ---------------------------------------------------------------------------

class _Proc:
    def __init__(self, rc=0):
        self.returncode, self.stdout, self.stderr = rc, "", ""


class TestLaunchFollowsTheStartedRun:
    def _gate(self):
        return ac.GateResult(True, None, run_id=RUN_ID, mode="live", n_actionable=1)

    def _begin_newer(self, tmp_path):
        """The daemon rewrote the queue between launch's gate and the
        coordinator's `begin`, which started the newer queue's run."""
        q = queue(gen=NEW_GEN)
        ac.start_cycle(ac.GateResult(True, None, run_id=NEW_RUN_ID, mode="live"), q,
                       now=datetime.now(timezone.utc), output_dir=tmp_path, launched=True)

    def test_newer_run_left_running_is_failed_not_the_gated_one(self, tmp_path):
        notifier = mock.Mock(return_value=True)

        def runner(cmd, **kw):
            self._begin_newer(tmp_path)
            return _Proc(0)
        with mock.patch.object(ac, "evaluate_gate", return_value=self._gate()):
            rc = ac.launch(output_dir=tmp_path, runner=runner, notifier=notifier)
        assert rc == ac.EXIT_ERROR
        assert ac.read_cycle(NEW_RUN_ID, tmp_path)["status"] == "failed"
        assert ac.read_cycle(RUN_ID, tmp_path) is None
        notifier.assert_called_once()

    def test_newer_run_completed_is_success(self, tmp_path):
        def runner(cmd, **kw):
            self._begin_newer(tmp_path)
            for s in ac.STAGES:
                ac.record_stage(NEW_RUN_ID, s, "started", output_dir=tmp_path)
                ac.record_stage(NEW_RUN_ID, s, "completed", output_dir=tmp_path)
            ac.finish_cycle(NEW_RUN_ID, output_dir=tmp_path)
            return _Proc(0)
        notifier = mock.Mock()
        with mock.patch.object(ac, "evaluate_gate", return_value=self._gate()):
            assert ac.launch(output_dir=tmp_path, runner=runner, notifier=notifier) == ac.EXIT_RUN
        notifier.assert_not_called()

    def test_older_manual_cycle_is_not_mistaken_for_this_launch(self, tmp_path):
        ac.start_cycle(ac.GateResult(True, None, run_id=NEW_RUN_ID, mode="live"), queue(gen=NEW_GEN),
                       now=datetime.now(timezone.utc) - timedelta(hours=1), output_dir=tmp_path)
        skip = ac.GateResult(False, ac.SKIP_QUEUE_NEAR_STALE, run_id=RUN_ID, mode="live")
        with mock.patch.object(ac, "evaluate_gate", side_effect=[self._gate(), skip]):
            rc = ac.launch(output_dir=tmp_path, runner=mock.Mock(return_value=_Proc(0)), notifier=mock.Mock())
        assert rc == ac.EXIT_SKIP
        assert ac.read_cycle(NEW_RUN_ID, tmp_path)["status"] == "running"   # untouched


# ---------------------------------------------------------------------------
# Prompt files point every stage at the snapshot
# ---------------------------------------------------------------------------

REPO = Path(__file__).resolve().parent.parent


class TestPromptsUseTheSnapshot:
    cmd = (REPO / ".claude" / "commands" / "rh-agentic-cycle.md").read_text(encoding="utf-8")

    @pytest.mark.parametrize("phrase", [
        "$RUN_DIR/execution_queue.json",
        "execution.agentic_research validate --queue $QUEUE",
        "--queue $QUEUE",
        "execution.agentic_cycle verify-queue <run_id>",
        "waits for the next cycle",
    ])
    def test_coordinator_pins(self, phrase):
        assert phrase in self.cmd

    def test_coordinator_never_points_a_stage_at_the_live_queue(self):
        # The only mention of the live queue is the explanation that stages must not read it.
        for ln in self.cmd.splitlines():
            if "$OUTPUT_DIR/execution_queue.json" in ln:
                assert re.search(r"\b(never|not|instead)\b", ln, re.IGNORECASE), ln

    @pytest.mark.parametrize("agent", ["rh-risk-manager", "rh-research-scout", "rh-strategy-analyst",
                                       "rh-trader"])
    def test_agents_read_the_queue_the_coordinator_gives(self, agent):
        text = (REPO / ".claude" / "agents" / f"{agent}.md").read_text(encoding="utf-8")
        assert "$QUEUE" in text

    def test_risk_manager_passes_the_snapshot_to_the_preflight(self):
        text = (REPO / ".claude" / "agents" / "rh-risk-manager.md").read_text(encoding="utf-8")
        assert '--queue "$QUEUE"' in text

