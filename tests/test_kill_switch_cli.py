"""Coverage wave 2: the kill switch's CLI and its fail-safe read paths.

``tests/test_kill_switch.py`` pins the class lifecycle and the OrderManager
wiring. This file covers what it leaves out: the ``python -m
execution.kill_switch`` CLI that the RUNBOOK tells the operator to use, the
unreadable-sentinel branches of ``reason()`` / ``soft_halt_reason()``, and the
no-op ``deactivate_soft_halt()``.

The safety property worth pinning: file *presence* is authoritative. A sentinel
whose content can't be read still reports the switch ACTIVE (the reason is
just blank), so an I/O error can never be mistaken for "trading allowed".

Every test points the module-level default paths at ``tmp_path`` so the CLI's
``GlobalKillSwitch()`` (no arguments) never touches a real OUTPUT_DIR, and
``send_alert`` is stubbed so nothing is dispatched.
"""

from __future__ import annotations

import sys
from pathlib import Path
from unittest import mock

import pytest

import execution.kill_switch as ks_mod
from execution.kill_switch import GlobalKillSwitch


@pytest.fixture()
def cli_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    """Redirect the CLI's default sentinel files into tmp_path."""
    hard = tmp_path / "KILL_SWITCH"
    soft = tmp_path / "SOFT_HALT"
    monkeypatch.setattr(ks_mod, "KILL_SWITCH_FILE", hard)
    monkeypatch.setattr(ks_mod, "SOFT_HALT_FILE", soft)
    # FLATTEN_ON_KILL would emit a flatten proposal; keep the CLI tests to the
    # switch itself.
    monkeypatch.setattr(ks_mod.settings, "FLATTEN_ON_KILL", False)
    with mock.patch("observability.alerts.send_alert") as m_alert:
        yield hard, soft, m_alert


def _run_cli(monkeypatch: pytest.MonkeyPatch, *argv: str) -> None:
    monkeypatch.setattr(sys, "argv", ["kill_switch", *argv])
    ks_mod._main()


class TestCliDefaultPaths:
    def test_no_arg_constructor_uses_module_defaults(self, cli_paths):
        hard, soft, _ = cli_paths
        ks = GlobalKillSwitch()
        assert ks._path == hard
        assert ks._soft_halt_path == soft

    def test_sentinel_override_puts_soft_halt_beside_it(self, tmp_path: Path, cli_paths):
        custom = tmp_path / "sub" / "KS"
        ks = GlobalKillSwitch(sentinel_file=custom)
        assert ks._soft_halt_path == custom.parent / "SOFT_HALT"


class TestCliCommands:
    def test_activate_writes_sentinel_with_reason(self, cli_paths, monkeypatch, capsys):
        hard, _, m_alert = cli_paths
        _run_cli(monkeypatch, "--activate", "--reason", "watchdog: heartbeat stale")
        assert hard.exists()
        assert "watchdog: heartbeat stale" in hard.read_text(encoding="utf-8")
        assert "Kill switch ACTIVATED" in capsys.readouterr().out
        assert m_alert.call_args.args[0] == "CRITICAL"

    def test_deactivate_removes_sentinel(self, cli_paths, monkeypatch, capsys):
        hard, _, _ = cli_paths
        GlobalKillSwitch().activate("x")
        _run_cli(monkeypatch, "--deactivate")
        assert not hard.exists()
        assert "Kill switch DEACTIVATED" in capsys.readouterr().out

    def test_soft_halt_activate_then_deactivate(self, cli_paths, monkeypatch, capsys):
        hard, soft, m_alert = cli_paths
        _run_cli(monkeypatch, "--activate-soft-halt", "--reason", "drawdown")
        assert soft.exists() and not hard.exists()
        assert "drawdown" in soft.read_text(encoding="utf-8")
        assert m_alert.call_args.args[0] == "WARNING"
        _run_cli(monkeypatch, "--deactivate-soft-halt")
        assert not soft.exists()
        out = capsys.readouterr().out
        assert "Soft halt ACTIVATED" in out and "Soft halt DEACTIVATED" in out

    def test_status_when_both_inactive(self, cli_paths, monkeypatch, capsys):
        _run_cli(monkeypatch, "--status")
        out = capsys.readouterr().out
        assert "Kill switch (HARD): INACTIVE" in out
        assert "Soft halt:          INACTIVE" in out
        assert "Reason:" not in out

    def test_status_when_both_active_prints_reasons_and_files(
        self, cli_paths, monkeypatch, capsys
    ):
        hard, soft, _ = cli_paths
        ks = GlobalKillSwitch()
        ks.activate("hard reason")
        ks.activate_soft_halt("soft reason")
        _run_cli(monkeypatch, "--status")
        out = capsys.readouterr().out
        assert "Kill switch (HARD): ACTIVE" in out
        assert "Soft halt:          ACTIVE" in out
        assert "hard reason" in out and "soft reason" in out
        assert f"File: {hard}" in out and f"File: {soft}" in out

    def test_status_with_empty_sentinels_says_none_stored(
        self, cli_paths, monkeypatch, capsys
    ):
        """A hand-touched (empty) sentinel is still ACTIVE; the CLI says no reason
        was stored rather than inventing one."""
        hard, soft, _ = cli_paths
        hard.write_text("", encoding="utf-8")
        soft.write_text("", encoding="utf-8")
        _run_cli(monkeypatch, "--status")
        out = capsys.readouterr().out
        assert "Kill switch (HARD): ACTIVE" in out
        assert out.count("(none stored)") == 2

    def test_requires_exactly_one_command(self, cli_paths, monkeypatch):
        with pytest.raises(SystemExit):
            _run_cli(monkeypatch)
        with pytest.raises(SystemExit):
            _run_cli(monkeypatch, "--activate", "--deactivate")


class TestUnreadableSentinelFailsSafe:
    """An unreadable sentinel must still read as ACTIVE (presence is authoritative)."""

    def test_hard_sentinel_that_is_a_directory(self, tmp_path: Path):
        hard = tmp_path / "KILL_SWITCH"
        hard.mkdir()  # exists, but read_text raises IsADirectoryError (an OSError)
        ks = GlobalKillSwitch(sentinel_file=hard)
        assert ks.is_active() is True
        assert ks.reason() == ""

    def test_soft_sentinel_that_is_a_directory(self, tmp_path: Path):
        soft = tmp_path / "SOFT_HALT"
        soft.mkdir()
        ks = GlobalKillSwitch(sentinel_file=tmp_path / "KILL_SWITCH", soft_halt_file=soft)
        assert ks.is_soft_halt_active() is True
        assert ks.soft_halt_reason() == ""

    def test_read_oserror_on_hard_reason(self, tmp_path: Path):
        ks = GlobalKillSwitch(sentinel_file=tmp_path / "KILL_SWITCH")
        ks._path.write_text("Activated at t\nreason", encoding="utf-8")
        with mock.patch.object(Path, "read_text", side_effect=PermissionError("denied")):
            assert ks.reason() == ""
        assert ks.is_active() is True

    def test_soft_halt_reason_empty_when_inactive(self, tmp_path: Path):
        ks = GlobalKillSwitch(sentinel_file=tmp_path / "KILL_SWITCH")
        assert ks.soft_halt_reason() == ""


class TestDeactivateSoftHaltNoop:
    def test_noop_when_not_active_leaves_hard_switch_alone(self, tmp_path: Path):
        ks = GlobalKillSwitch(sentinel_file=tmp_path / "KILL_SWITCH")
        with mock.patch("observability.alerts.send_alert"):
            ks.activate("keep me")
        ks.deactivate_soft_halt()  # soft halt was never set
        assert ks.is_active() is True
        assert ks.is_soft_halt_active() is False


class TestFlattenOnKill:
    def test_activate_emits_flatten_proposal_into_sentinel_dir(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(ks_mod.settings, "FLATTEN_ON_KILL", True)
        ks = GlobalKillSwitch(sentinel_file=tmp_path / "KILL_SWITCH")
        with mock.patch("observability.alerts.send_alert"), mock.patch(
            "execution.flatten_proposal.emit_flatten_proposal"
        ) as m_emit:
            ks.activate("drawdown breach")
        m_emit.assert_called_once_with(reason="drawdown breach", output_dir=tmp_path)
        assert ks.is_active()

    def test_flatten_proposal_failure_never_undoes_activation(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ):
        monkeypatch.setattr(ks_mod.settings, "FLATTEN_ON_KILL", True)
        ks = GlobalKillSwitch(sentinel_file=tmp_path / "KILL_SWITCH")
        with mock.patch("observability.alerts.send_alert"), mock.patch(
            "execution.flatten_proposal.emit_flatten_proposal",
            side_effect=RuntimeError("macro cache unreadable"),
        ):
            ks.activate("x")
        assert ks.is_active()
