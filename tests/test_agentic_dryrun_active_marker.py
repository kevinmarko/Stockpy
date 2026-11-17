"""The agentic dry run's "in progress" marker and the running-cycle guard, both directions.

* A dry run holds ``<sandbox>/active.json`` from ``create`` until ``end``; the
  real cycle's gate skips with ``dryrun_active`` while it is live, and a
  crashed dry run's marker expires (heartbeat staleness bound + lifetime).
* The dry run re-checks for a running real cycle at each live-input step
  (``guard``), and ``create``/``begin`` use set-then-check so a start at the
  same moment cannot slip both sides past each other.

Fully offline: no Robinhood tool, no claude CLI, no network.
"""
from __future__ import annotations

import contextlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

from execution import agentic_cycle as ac
from execution import agentic_dryrun as dr

# 10:10 ET on a Tuesday: inside regular hours, far from the close.
NOW = datetime(2026, 11, 10, 15, 10, tzinfo=timezone.utc)
DRY_ID = "dryrun-20261110T151000Z"
GEN = "2026-11-10T15:00:00+00:00"
RUN_ID = "20261110T150000Z"


@pytest.fixture
def out(tmp_path, monkeypatch):
    from settings import settings
    import execution.kill_switch as ks
    monkeypatch.setattr(settings, "ROBINHOOD_MAX_NOTIONAL_PER_ORDER", 50.0, raising=False)
    monkeypatch.setattr(ks, "KILL_SWITCH_FILE", tmp_path / "KILL_SWITCH", raising=False)
    return tmp_path / "output"


def make(out, now=NOW, **kw):
    kw.setdefault("price", 12.34)
    kw.setdefault("sector", "Consumer Cyclical")
    return dr.create("F", output_dir=out, now=now, **kw)


def marker_path(out, dryrun_id=DRY_ID) -> Path:
    return out / "agentic" / "dryrun" / dryrun_id / dr.ACTIVE_FILENAME


def real_queue():
    return {"mode": "live", "generated_at": GEN, "kill_switch_active": False, "intents": [
        {"client_order_id": "c-T", "symbol": "T", "side": "buy", "allow_place": True, "gate_allowed": True}]}


@contextlib.contextmanager
def live_state():
    from settings import settings
    with mock.patch.object(settings, "ROBINHOOD_EXECUTION_MODE", "live"), \
            mock.patch("execution.kill_switch.GlobalKillSwitch.is_active", return_value=False), \
            mock.patch("shared.market_hours.is_us_market_open_now", return_value=True):
        yield


def start_real_cycle(out):
    run = out / "agentic" / "20261110T145900Z"
    run.mkdir(parents=True, exist_ok=True)
    (run / "cycle.json").write_text(json.dumps(
        {"status": "running", "started_at": datetime.now(timezone.utc).isoformat()}))


# ---------------------------------------------------------------------------
# The marker's lifecycle
# ---------------------------------------------------------------------------

class TestMarkerLifecycle:
    def test_create_holds_a_marker_in_the_sandbox(self, out):
        p = make(out)
        m = json.loads(marker_path(out).read_text())
        assert m["dryrun_id"] == DRY_ID and m["agentic_dry_run"] is True
        assert m["started_at"] == m["heartbeat_at"] == NOW.isoformat()
        assert m["pid"] == os.getpid()
        assert Path(p["sandbox"]) == marker_path(out).parent
        live = dr.active_dry_run(out, now=NOW + timedelta(minutes=1))
        assert live["dryrun_id"] == DRY_ID

    def test_end_releases_and_is_idempotent(self, out):
        make(out)
        assert dr.end(DRY_ID, out, now=NOW)["released"] is True
        assert not marker_path(out).exists()
        assert dr.active_dry_run(out, now=NOW) is None
        assert dr.end(DRY_ID, out, now=NOW)["released"] is False
        manifest = json.loads((marker_path(out).parent / dr.MANIFEST_FILENAME).read_text())
        assert manifest["ended_at"] == NOW.isoformat()

    def test_guard_after_end_refuses_and_writes_no_marker(self, out):
        make(out)
        dr.end(DRY_ID, out, now=NOW)
        with pytest.raises(RuntimeError, match="already ended"):
            dr.guard(DRY_ID, out, now=NOW + timedelta(minutes=1))
        assert not marker_path(out).exists()

    def test_preflight_after_end_does_not_resurrect_the_marker(self, out):
        p = make(out)
        dr.end(DRY_ID, out, now=NOW)
        dr.run_preflight(p["dryrun_id"], assume_market_open=True, output_dir=out)
        assert not marker_path(out).exists()

    def test_cli_guard_and_end(self, out, capsys):
        make(out)
        assert dr.main(["--output-dir", str(out), "guard", DRY_ID]) == dr.EXIT_REFUSED  # past lifetime (NOW is old)
        assert dr.main(["--output-dir", str(out), "end", DRY_ID]) == dr.EXIT_OK
        assert json.loads(capsys.readouterr().out.strip().splitlines()[-1])["released"] is True

    def test_failed_create_leaves_no_marker(self, out, monkeypatch):
        monkeypatch.setattr(dr, "fixture_inputs", mock.Mock(side_effect=OSError("disk full")))
        with pytest.raises(OSError):
            make(out)
        assert dr.active_dry_run(out, now=NOW) is None


# ---------------------------------------------------------------------------
# Staleness: a crashed dry run never blocks real cycles for long
# ---------------------------------------------------------------------------

class TestStaleness:
    def test_live_within_the_heartbeat_bound(self, out):
        make(out)
        within = NOW + timedelta(minutes=dr.ACTIVE_STALE_AFTER_MINUTES - 1)
        assert dr.active_dry_run(out, now=within) is not None

    def test_stale_after_the_heartbeat_bound(self, out):
        make(out)
        past = NOW + timedelta(minutes=dr.ACTIVE_STALE_AFTER_MINUTES + 1)
        assert dr.active_dry_run(out, now=past) is None

    def test_heartbeat_extends_it_but_never_past_the_lifetime(self, out):
        make(out)
        t = NOW
        while (t - NOW).total_seconds() < (dr.ACTIVE_MAX_LIFETIME_MINUTES - 20) * 60:
            t += timedelta(minutes=20)
            dr.heartbeat(DRY_ID, out, now=t)
            assert dr.active_dry_run(out, now=t + timedelta(minutes=5)) is not None
        beyond = NOW + timedelta(minutes=dr.ACTIVE_MAX_LIFETIME_MINUTES + 1)
        dr.heartbeat(DRY_ID, out, now=beyond)               # fresh heartbeat...
        assert dr.active_dry_run(out, now=beyond) is None   # ...but past the lifetime

    def test_guard_refuses_past_the_lifetime(self, out):
        make(out)
        with pytest.raises(RuntimeError, match="longer than"):
            dr.guard(DRY_ID, out, now=NOW + timedelta(minutes=dr.ACTIVE_MAX_LIFETIME_MINUTES + 1))

    def test_unreadable_marker_counts_from_its_mtime(self, out):
        make(out)
        path = marker_path(out)
        path.write_text("{not json")
        ts = NOW.timestamp()
        os.utime(path, (ts, ts))
        fresh = dr.active_dry_run(out, now=NOW + timedelta(minutes=5))
        assert fresh is not None and fresh["unreadable"] is True        # fail closed while fresh
        assert dr.active_dry_run(out, now=NOW + timedelta(minutes=dr.ACTIVE_STALE_AFTER_MINUTES + 1)) is None

    def test_old_sandboxes_are_not_read(self, out):
        old = out / "agentic" / "dryrun" / "dryrun-20261101T150000Z"
        old.mkdir(parents=True)
        (old / dr.ACTIVE_FILENAME).write_text(json.dumps(
            {"dryrun_id": old.name, "started_at": NOW.isoformat(), "heartbeat_at": NOW.isoformat()}))
        assert dr.active_dry_run(out, now=NOW) is None

    def test_unlistable_dryrun_folder_raises(self, out, monkeypatch):
        (out / "agentic" / "dryrun").mkdir(parents=True)

        def denied(self):
            raise PermissionError("denied")
        monkeypatch.setattr(Path, "iterdir", denied)
        with pytest.raises(PermissionError):
            dr.active_dry_run(out, now=NOW)


# ---------------------------------------------------------------------------
# Direction 1: the real cycle never starts while a dry run is live
# ---------------------------------------------------------------------------

class TestRealCycleGate:
    def test_pure_gate_skips_last(self):
        args = dict(now=NOW, settings_mode="live", kill_switch_active=False, market_open=True)
        g = ac.gate(real_queue(), dryrun_active={"dryrun_id": DRY_ID}, **args)
        assert not g.run and g.reason == ac.SKIP_DRYRUN_ACTIVE == "dryrun_active"
        assert g.dryrun_id == DRY_ID and g.run_id == RUN_ID
        # A more basic reason still wins (the marker only matters when it's what stopped a run).
        assert ac.gate(real_queue(), dryrun_active={"dryrun_id": DRY_ID},
                       **dict(args, market_open=False)).reason == ac.SKIP_MARKET_CLOSED

    def test_evaluate_gate_skips_while_live_and_runs_once_stale_or_ended(self, out):
        out.mkdir(parents=True)
        (out / "execution_queue.json").write_text(json.dumps(real_queue()))
        make(out)
        with live_state():
            assert ac.evaluate_gate(out, now=NOW + timedelta(minutes=2)).reason == ac.SKIP_DRYRUN_ACTIVE
            stale = NOW + timedelta(minutes=dr.ACTIVE_STALE_AFTER_MINUTES + 1)
            assert ac.evaluate_gate(out, now=stale).run          # crashed dry run expired
            dr.end(DRY_ID, out, now=NOW)
            assert ac.evaluate_gate(out, now=NOW + timedelta(minutes=2)).run

    def test_marker_read_error_is_a_state_unavailable_skip(self, out):
        out.mkdir(parents=True)
        (out / "execution_queue.json").write_text(json.dumps(real_queue()))
        with live_state(), mock.patch.object(dr, "active_dry_run", side_effect=PermissionError("x")):
            assert ac.evaluate_gate(out, now=NOW).reason == ac.SKIP_STATE_UNAVAILABLE

    def test_begin_skips_quietly_not_as_a_failure(self, out, capsys):
        out.mkdir(parents=True)
        (out / "execution_queue.json").write_text(json.dumps(real_queue()))
        make(out)
        real = ac.evaluate_gate
        notifier = mock.Mock()
        with live_state(), mock.patch.object(ac, "_default_notifier", return_value=notifier), \
                mock.patch.object(ac, "evaluate_gate",
                                  side_effect=lambda o, **kw: real(o, now=NOW + timedelta(minutes=2), **kw)):
            assert ac.main(["--output-dir", str(out), "begin", "--launched"]) == ac.EXIT_SKIP
        assert json.loads(capsys.readouterr().out)["reason"] == ac.SKIP_DRYRUN_ACTIVE
        assert ac.read_cycle(RUN_ID, out) is None
        notifier.assert_not_called()

    def test_begin_backs_out_when_a_dry_run_starts_at_the_same_moment(self, out, capsys):
        """Set-then-check: the gate saw no marker, the dry run wrote one before
        begin's post-start check, so begin removes what it wrote and skips."""
        out.mkdir(parents=True)
        (out / "execution_queue.json").write_text(json.dumps(real_queue()))
        real = ac.evaluate_gate
        seen = iter([None, {"dryrun_id": DRY_ID}])
        with live_state(), mock.patch.object(ac, "_active_dry_run", side_effect=lambda o, n: next(seen)), \
                mock.patch.object(ac, "evaluate_gate", side_effect=lambda o, **kw: real(o, now=NOW, **kw)):
            assert ac.main(["--output-dir", str(out), "begin", "--launched"]) == ac.EXIT_SKIP
        res = json.loads(capsys.readouterr().out)
        assert res["reason"] == ac.SKIP_DRYRUN_ACTIVE and res["dryrun_id"] == DRY_ID
        assert ac.read_cycle(RUN_ID, out) is None
        assert not ac.queue_snapshot_path(RUN_ID, out).exists()
        # Nothing was marked handled: the next tick can run once the dry run ends.
        with live_state(), mock.patch.object(ac, "_active_dry_run", return_value=None):
            assert ac.evaluate_gate(out, now=NOW).run

    def test_launch_after_a_dry_run_backout_is_a_skip(self, out):
        """launch's gate passed, the coordinator's begin backed out for a dry
        run: launch re-gates, sees the marker and reports a skip, no alert."""
        out.mkdir(parents=True)
        (out / "execution_queue.json").write_text(json.dumps(real_queue()))
        notifier = mock.Mock()
        ok = ac.GateResult(True, None, run_id=RUN_ID, mode="live", n_actionable=1)
        skip = ac.GateResult(False, ac.SKIP_DRYRUN_ACTIVE, run_id=RUN_ID, mode="live", dryrun_id=DRY_ID)

        class _Proc:
            returncode, stdout, stderr = 0, "", ""
        with mock.patch.object(ac, "evaluate_gate", side_effect=[ok, skip]):
            rc = ac.launch(output_dir=out, runner=mock.Mock(return_value=_Proc()), notifier=notifier)
        assert rc == ac.EXIT_SKIP
        notifier.assert_not_called()


# ---------------------------------------------------------------------------
# Direction 2: the dry run re-checks at each live-input step
# ---------------------------------------------------------------------------

class TestDryRunGuard:
    def test_guard_ok_refreshes_the_heartbeat(self, out):
        make(out)
        later = NOW + timedelta(minutes=10)
        res = dr.guard(DRY_ID, out, now=later)
        assert res["ok"] and res["heartbeat_at"] == later.isoformat()
        m = json.loads(marker_path(out).read_text())
        assert m["heartbeat_at"] == later.isoformat() and m["started_at"] == NOW.isoformat()

    def test_guard_refuses_once_a_real_cycle_runs(self, out):
        make(out)
        start_real_cycle(out)
        with pytest.raises(RuntimeError, match="real agentic cycle is running"):
            dr.guard(DRY_ID, out, now=NOW + timedelta(minutes=10))

    def test_guard_cli_exit_codes(self, out):
        now = datetime.now(timezone.utc).replace(microsecond=0)
        p = dr.create("F", output_dir=out, now=now, price=12.34, sector="Consumer Cyclical")
        assert dr.main(["--output-dir", str(out), "guard", p["dryrun_id"]]) == dr.EXIT_OK
        start_real_cycle(out)
        assert dr.main(["--output-dir", str(out), "guard", p["dryrun_id"]]) == dr.EXIT_REFUSED

    def test_guard_on_unknown_dry_run_is_unusable(self, out):
        assert dr.main(["--output-dir", str(out), "guard", "dryrun-20261110T000000Z"]) == dr.EXIT_UNUSABLE

    def test_create_rechecks_after_writing_the_marker(self, out, monkeypatch):
        """Set-then-check on the dry-run side: a real cycle that started
        between the pre-check and the marker write is still caught, and the
        half-made sandbox (marker included) is removed."""
        calls = {"n": 0}
        real = dr.ensure_no_running_cycle

        def second_call_sees_a_cycle(output_dir=None):
            calls["n"] += 1
            if calls["n"] == 2:
                assert marker_path(out).exists()     # the marker was written first
                start_real_cycle(out)
            return real(output_dir)
        monkeypatch.setattr(dr, "ensure_no_running_cycle", second_call_sees_a_cycle)
        with pytest.raises(RuntimeError, match="real agentic cycle is running"):
            make(out)
        assert not marker_path(out).parent.exists()
        assert dr.active_dry_run(out, now=NOW) is None


# ---------------------------------------------------------------------------
# The coordinator prompt runs the guard around every live step and always ends
# ---------------------------------------------------------------------------

class TestDryrunCommand:
    text = (Path(__file__).resolve().parent.parent / ".claude" / "commands" / "rh-agentic-dryrun.md"
            ).read_text(encoding="utf-8")

    def test_guard_and_end_are_wired(self):
        assert "python3 -m execution.agentic_dryrun guard <dryrun_id>" in self.text
        assert "python3 -m execution.agentic_dryrun end <dryrun_id>" in self.text
        assert "always finish with\nstep 6" in self.text

    @pytest.mark.parametrize("section", ["## 2. Risk Manager", "## 4. Scout and Analyst"])
    def test_live_steps_guard_before_and_after(self, section):
        body = self.text.split(section, 1)[1].split("\n## ", 1)[0]
        assert "**before**" in body and "**after**" in body and "`guard`" in body
