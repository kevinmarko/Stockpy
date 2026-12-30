"""
tests/test_preflight.py
=======================
Unit tests for ``scripts/preflight_check.py``.

Testing strategy
----------------
Every check function is tested in isolation: real file-system interactions use
``pytest``'s ``tmp_path`` fixture for a private temporary directory, and the
``settings`` singleton plus ``_REPO_ROOT`` constant are patched to point at
that directory so tests run without a pre-existing repo state (no live broker
credentials, no real database, no real heartbeat file).

All tests use ``patch("scripts.preflight_check.settings", ...)`` rather than
patching the global ``settings`` object because each check function reads
``settings.*`` attributes at call time — the patch must be in place before the
check body executes.

Coverage
--------
* Every ``check_*`` function produces a ``CheckResult`` with a non-empty
  ``reason`` string for both PASS and FAIL outcomes.
* Edge cases: missing files, stale heartbeat, expired reports, invalid ISO
  dates, active kill switch, ``paper_trading_mode`` warning-vs-blocking.
* ``run_checks(skip=[...])`` marks skipped checks as PASS with "(skipped)"
  reason while still including them in the result list.
* ``main()`` returns exit code 0 when all checks pass, 1 when any fail.
* ``main(["--json", ...])`` emits a valid JSON array with the required keys.
"""

from __future__ import annotations

import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Shared helper
# ---------------------------------------------------------------------------

def _settings(tmp_path: Path, **overrides) -> MagicMock:
    """Build a MagicMock that looks like ``settings`` for a single check test.

    All fields relevant to the preflight script have sensible test defaults
    (keys configured, paper mode, dry-run off, output dir = tmp_path).
    Pass keyword overrides to test specific failure conditions.

    Parameters
    ----------
    tmp_path:
        The ``pytest`` temporary directory.  Used as the default for
        ``OUTPUT_DIR`` so file-based checks (heartbeat, block log) look in an
        isolated location.
    **overrides:
        Any setting attribute to override from its test default, e.g.
        ``DRY_RUN=True``, ``PAPER_TRADING_START_DATE=None``.
    """
    m = MagicMock()
    m.FRED_API_KEY = overrides.get("FRED_API_KEY", "valid_key_abc123")
    m.fred_key_is_leaked = overrides.get("fred_key_is_leaked", False)
    m.PAPER_TRADING = overrides.get("PAPER_TRADING", True)
    m.DRY_RUN = overrides.get("DRY_RUN", False)
    m.OUTPUT_DIR = overrides.get("OUTPUT_DIR", tmp_path)
    # LOCAL_DATA_ROOT (PR #718) — default to a private tmp_path subdirectory so
    # the OUTPUT_DIR/LOCAL_DATA_ROOT parity check (TestOutputDirMatchesLocalDataRoot)
    # never touches the real machine's actual ~/.stockpy_local.
    m.LOCAL_DATA_ROOT = overrides.get("LOCAL_DATA_ROOT", tmp_path / "local_data_root")
    m.PAPER_TRADING_START_DATE = overrides.get("PAPER_TRADING_START_DATE", None)
    # ADVISORY_ONLY defaults to True (project default) so tests that call
    # run_checks() without an override don't trigger the broker checks.
    m.ADVISORY_ONLY = overrides.get("ADVISORY_ONLY", True)
    m.MACRO_REGIME_GATE_ENABLED = overrides.get("MACRO_REGIME_GATE_ENABLED", True)
    # Key-rotation dates — default None (unset = warning-level PASS, not blocking).
    m.FRED_KEY_ROTATED_DATE = overrides.get("FRED_KEY_ROTATED_DATE", None)
    # Robinhood execution bridge (Tier 8) — default off/no cap/MFA configured so
    # the Robinhood checks are clean-PASS unless a test overrides them.
    m.ROBINHOOD_EXECUTION_MODE = overrides.get("ROBINHOOD_EXECUTION_MODE", "off")
    m.ROBINHOOD_MAX_NOTIONAL_PER_ORDER = overrides.get(
        "ROBINHOOD_MAX_NOTIONAL_PER_ORDER", 0.0
    )
    # Default False (not the real code's own default of True): m is a bare
    # MagicMock, and MagicMock.__bool__ is always truthy, so leaving this
    # unset would make check_state_snapshot_fresh's _paused_for_market_hours()
    # helper read a truthy gate and fall through to a REAL, wall-clock-dependent
    # is_extended_hours() call -- exactly the flakiness class this fix exists to
    # prevent. False here reproduces every pre-existing test's assumption (gate
    # off -> staleness always fails) deterministically; see TestStateSnapshotFresh
    # for tests that explicitly override this to True.
    m.ORCHESTRATOR_EXTENDED_HOURS_ONLY = overrides.get("ORCHESTRATOR_EXTENDED_HOURS_ONLY", False)
    # Prompt Registry (real settings.py defaults: disabled, http backend, no
    # signing key) so tests that don't touch this check get a clean PASS.
    m.PROMPT_REGISTRY_ENABLED = overrides.get("PROMPT_REGISTRY_ENABLED", False)
    m.PROMPT_REGISTRY_BACKEND = overrides.get("PROMPT_REGISTRY_BACKEND", "http")
    m.PROMPT_REGISTRY_SIGNING_KEY = overrides.get("PROMPT_REGISTRY_SIGNING_KEY", None)
    return m


# ---------------------------------------------------------------------------
# fred_key_configured
# ---------------------------------------------------------------------------

class TestFredKeyConfigured:
    """Verify FRED_API_KEY presence and integrity.

    ``settings.fred_key_is_leaked`` is a property that compares the key
    against known-compromised values; we mock it directly rather than using a
    real compromised key in tests.
    """

    def test_passes_with_valid_key(self, tmp_path):
        """A non-empty, non-leaked key produces a PASS result."""
        from scripts.preflight_check import check_fred_key_configured
        s = _settings(tmp_path, FRED_API_KEY="abc123", fred_key_is_leaked=False)
        with patch("scripts.preflight_check.settings", s):
            r = check_fred_key_configured()
        assert r.passed
        assert r.name == "fred_key_configured"

    def test_fails_missing_key(self, tmp_path):
        """An empty FRED_API_KEY produces a FAIL with a "not set" reason."""
        from scripts.preflight_check import check_fred_key_configured
        s = _settings(tmp_path, FRED_API_KEY="")
        with patch("scripts.preflight_check.settings", s):
            r = check_fred_key_configured()
        assert not r.passed
        assert "not set" in r.reason

    def test_fails_leaked_key(self, tmp_path):
        """A key that matches a known-compromised value produces a FAIL.

        This prevents a repo-committed leaked key from silently passing the
        preflight gate and reaching production.
        """
        from scripts.preflight_check import check_fred_key_configured
        s = _settings(tmp_path, FRED_API_KEY="leaked", fred_key_is_leaked=True)
        with patch("scripts.preflight_check.settings", s):
            r = check_fred_key_configured()
        assert not r.passed
        assert "compromised" in r.reason.lower() or "leaked" in r.reason.lower()


# ---------------------------------------------------------------------------
# paper_trading_mode
# ---------------------------------------------------------------------------

class TestPaperTradingMode:
    """PAPER_TRADING=False is a warning, not a hard failure.

    Going live is a deliberate operator decision.  The check surfaces the
    configuration prominently (warning icon in the table) without blocking
    the go-live gate — which the operator may be trying to cross intentionally.
    """

    def test_passes_and_warns_when_live(self, tmp_path):
        """PAPER_TRADING=False → passed=True AND warning=True.

        The warning flag ensures the output table shows ⚠️ rather than ✅
        so the operator cannot miss it.  The exit code is still 0.
        """
        from scripts.preflight_check import check_paper_trading_mode
        s = _settings(tmp_path, PAPER_TRADING=False)
        with patch("scripts.preflight_check.settings", s):
            r = check_paper_trading_mode()
        assert r.passed
        assert r.warning
        assert "LIVE TRADING" in r.reason.upper() or "live" in r.reason.lower()

    def test_passes_without_warning_in_paper(self, tmp_path):
        """PAPER_TRADING=True → passed=True AND warning=False (clean pass)."""
        from scripts.preflight_check import check_paper_trading_mode
        s = _settings(tmp_path, PAPER_TRADING=True)
        with patch("scripts.preflight_check.settings", s):
            r = check_paper_trading_mode()
        assert r.passed
        assert not r.warning


# ---------------------------------------------------------------------------
# dry_run_disabled
# ---------------------------------------------------------------------------

class TestDryRunDisabled:
    """DRY_RUN must be False for orders to reach the broker."""

    def test_fails_when_dry_run_true(self, tmp_path):
        """DRY_RUN=True → FAIL so the operator cannot accidentally go live in
        dry-run mode where orders are logged but never submitted."""
        from scripts.preflight_check import check_dry_run_disabled
        s = _settings(tmp_path, DRY_RUN=True)
        with patch("scripts.preflight_check.settings", s):
            r = check_dry_run_disabled()
        assert not r.passed
        assert "DRY_RUN" in r.reason

    def test_passes_when_false(self, tmp_path):
        """DRY_RUN=False → PASS."""
        from scripts.preflight_check import check_dry_run_disabled
        s = _settings(tmp_path, DRY_RUN=False)
        with patch("scripts.preflight_check.settings", s):
            r = check_dry_run_disabled()
        assert r.passed


# ---------------------------------------------------------------------------
# kill_switch_inactive
# ---------------------------------------------------------------------------

class TestKillSwitchInactive:
    """The KILL_SWITCH sentinel file must not exist before starting the orchestrator.

    An active kill switch causes ``OrderManager`` to raise
    ``KillSwitchActiveError`` on every order submission, so the orchestrator
    would fail immediately after opening.
    """

    def test_passes_when_inactive(self, tmp_path):
        """No sentinel file → PASS (kill switch inactive)."""
        from scripts.preflight_check import check_kill_switch_inactive
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_kill_switch_inactive()
        assert r.passed

    def test_fails_when_active(self, tmp_path):
        """Sentinel file present → FAIL.

        We write the sentinel file directly and patch
        ``execution.kill_switch.KILL_SWITCH_FILE`` (the module-level constant
        evaluated at import time) to point at it.  We cannot patch the
        ``settings.OUTPUT_DIR`` path because ``KILL_SWITCH_FILE`` is already
        bound to a ``Path`` value by the time the module is imported.
        """
        from scripts.preflight_check import check_kill_switch_inactive
        sentinel = tmp_path / "KILL_SWITCH"
        sentinel.write_text("preflight test", encoding="utf-8")
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s):
            with patch("execution.kill_switch.KILL_SWITCH_FILE", sentinel):
                r = check_kill_switch_inactive()
        assert not r.passed
        assert "ACTIVE" in r.reason.upper()


# ---------------------------------------------------------------------------
# heartbeat_fresh
# ---------------------------------------------------------------------------

class TestHeartbeatFresh:
    """The orchestrator heartbeat file must exist and be recent.

    ``main_orchestrator._heartbeat()`` writes ``OUTPUT_DIR/heartbeat.txt``
    every 60 seconds.  A missing or stale file indicates the orchestrator
    has crashed or was never started.
    """

    def test_passes_fresh_heartbeat(self, tmp_path):
        """A heartbeat written moments ago must pass within any reasonable window."""
        from scripts.preflight_check import check_heartbeat_fresh
        hb = tmp_path / "heartbeat.txt"
        hb.write_text(datetime.now(timezone.utc).isoformat(), encoding="utf-8")
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_heartbeat_fresh(max_age_hours=1.0)
        assert r.passed

    def test_fails_stale_heartbeat(self, tmp_path):
        """A heartbeat older than ``max_age_hours`` must produce a FAIL.

        The reason string must mention "old" so the operator immediately
        understands the issue without reading the code.
        """
        from scripts.preflight_check import check_heartbeat_fresh
        hb = tmp_path / "heartbeat.txt"
        stale_ts = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        hb.write_text(stale_ts, encoding="utf-8")
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_heartbeat_fresh(max_age_hours=2.0)
        assert not r.passed
        assert "old" in r.reason.lower()

    def test_fails_missing_heartbeat(self, tmp_path):
        """A missing heartbeat file → FAIL with "not found" in the reason.

        An absent file means either the orchestrator has never been run in
        this environment (required for go-live) or ``OUTPUT_DIR`` is wrong.
        """
        from scripts.preflight_check import check_heartbeat_fresh
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_heartbeat_fresh()
        assert not r.passed
        assert "not found" in r.reason

    # -----------------------------------------------------------------------
    # Daemon-deployment softening: a persistent daemon (desktop/
    # orchestrator_daemon.py) never writes heartbeat.txt at all, even when
    # perfectly healthy, so a stale/missing reading alone is ambiguous. When
    # _daemon_confirmed_alive() independently verifies the daemon pid is
    # alive right now, this degrades a would-be FAIL to a warning-only PASS
    # -- mirroring state_snapshot_fresh's market-hours-pause precedent.
    # Every test here follows TestDaemonPidAlive's exact isolation idiom:
    # patch.object(run_status.os, "kill", ...) to control pid liveness
    # deterministically, never the real OS.
    # -----------------------------------------------------------------------

    def test_missing_heartbeat_softens_to_warning_when_daemon_confirmed_alive(self, tmp_path):
        """(the operator's real scenario) No heartbeat.txt at all, but a
        daemon.json naming a pid that's externally verified alive -> warning
        PASS, not a blocking FAIL, with the daemon-alive explanation in the
        reason."""
        from scripts.preflight_check import check_heartbeat_fresh
        from pilots import run_status

        payload = {"pid": 4242, "state": "started", "started_at": "2026-08-13T05:00:00+00:00"}
        (tmp_path / "daemon.json").write_text(json.dumps(payload), encoding="utf-8")
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s), \
             patch.object(run_status.os, "kill", return_value=None):
            r = check_heartbeat_fresh()

        assert r.passed  # softened: warning, not a blocking FAIL
        assert r.warning is True
        assert "not found" in r.reason
        assert "confirmed alive right now" in r.reason
        assert "not evidence of an outage" in r.reason

    def test_stale_heartbeat_softens_to_warning_when_daemon_confirmed_alive(self, tmp_path):
        """A genuinely stale heartbeat.txt, but a confirmed-alive daemon pid
        alongside it -> warning PASS, not FAIL. The reason still reports the
        real staleness (the number itself is not hidden), just no longer
        treated as a blocking failure."""
        from scripts.preflight_check import check_heartbeat_fresh
        from pilots import run_status

        hb = tmp_path / "heartbeat.txt"
        stale_ts = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        hb.write_text(stale_ts, encoding="utf-8")
        payload = {"pid": 4242, "state": "started", "started_at": "2026-08-13T05:00:00+00:00"}
        (tmp_path / "daemon.json").write_text(json.dumps(payload), encoding="utf-8")
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s), \
             patch.object(run_status.os, "kill", return_value=None):
            r = check_heartbeat_fresh(max_age_hours=2.0)

        assert r.passed
        assert r.warning is True
        assert "old" in r.reason.lower()
        assert "confirmed alive right now" in r.reason

    def test_stale_heartbeat_still_fails_when_daemon_pid_is_dead(self, tmp_path):
        """A stale heartbeat AND a daemon.json naming a pid that no longer
        exists -> the original hard FAIL is completely untouched. Softening
        must never mask a genuine outage."""
        from scripts.preflight_check import check_heartbeat_fresh
        from pilots import run_status

        hb = tmp_path / "heartbeat.txt"
        stale_ts = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        hb.write_text(stale_ts, encoding="utf-8")
        payload = {"pid": 9999, "state": "started", "started_at": "2026-08-13T05:00:00+00:00"}
        (tmp_path / "daemon.json").write_text(json.dumps(payload), encoding="utf-8")
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s), \
             patch.object(run_status.os, "kill", side_effect=ProcessLookupError):
            r = check_heartbeat_fresh(max_age_hours=2.0)

        assert not r.passed
        assert not r.warning
        assert "orchestrator may be down" in r.reason

    def test_missing_heartbeat_still_fails_with_no_daemon_json(self, tmp_path):
        """No heartbeat.txt AND no daemon.json at all (e.g. a non-daemon
        deployment, or a fresh clone) -> the original hard FAIL, unchanged.
        Absence of daemon.json is never itself treated as "confirmed
        alive"."""
        from scripts.preflight_check import check_heartbeat_fresh

        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_heartbeat_fresh()

        assert not r.passed
        assert not r.warning
        assert "not found" in r.reason

    def test_malformed_daemon_json_does_not_soften_and_never_raises(self, tmp_path):
        """An unparseable daemon.json must never be treated as "confirmed
        alive" (that would fabricate a signal from garbage input) and must
        never raise -- _daemon_confirmed_alive() degrades to False, so
        heartbeat_fresh keeps its original hard-FAIL behavior."""
        from scripts.preflight_check import check_heartbeat_fresh

        (tmp_path / "daemon.json").write_text("{not valid json", encoding="utf-8")
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_heartbeat_fresh()  # must not raise

        assert not r.passed
        assert not r.warning
        assert "not found" in r.reason


class TestDaemonConfirmedAliveHelper:
    """Direct unit coverage for the small, standalone
    _daemon_confirmed_alive() helper used by check_heartbeat_fresh --
    deliberately a separate function from check_daemon_pid_alive's own
    (already independently tested) implementation, so exercised here too."""

    def test_no_daemon_json_returns_false(self, tmp_path):
        from scripts.preflight_check import _daemon_confirmed_alive
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s):
            assert _daemon_confirmed_alive() is False

    def test_non_dict_json_returns_false(self, tmp_path):
        from scripts.preflight_check import _daemon_confirmed_alive
        (tmp_path / "daemon.json").write_text("[1, 2, 3]", encoding="utf-8")
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s):
            assert _daemon_confirmed_alive() is False

    def test_live_pid_returns_true(self, tmp_path):
        from scripts.preflight_check import _daemon_confirmed_alive
        from pilots import run_status
        (tmp_path / "daemon.json").write_text(json.dumps({"pid": 123}), encoding="utf-8")
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s), \
             patch.object(run_status.os, "kill", return_value=None):
            assert _daemon_confirmed_alive() is True

    def test_dead_pid_returns_false(self, tmp_path):
        from scripts.preflight_check import _daemon_confirmed_alive
        from pilots import run_status
        (tmp_path / "daemon.json").write_text(json.dumps({"pid": 9999}), encoding="utf-8")
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s), \
             patch.object(run_status.os, "kill", side_effect=ProcessLookupError):
            assert _daemon_confirmed_alive() is False

    def test_unusable_pid_returns_false_never_raises(self, tmp_path):
        """An inconclusive/unknown liveness probe must degrade to False
        (not confirmed alive), never raise -- consistent with this helper's
        deliberately conservative "only a genuine confirmation softens the
        gate" contract."""
        from scripts.preflight_check import _daemon_confirmed_alive
        (tmp_path / "daemon.json").write_text(json.dumps({"pid": "not-a-pid"}), encoding="utf-8")
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s):
            assert _daemon_confirmed_alive() is False  # must not raise


# ---------------------------------------------------------------------------
# db_exists
# ---------------------------------------------------------------------------

class TestDbExists:
    """The SQLite database must exist and be non-empty.

    ``check_db_exists()`` resolves its PRIMARY candidate via
    ``db_config.resolve_database_url()`` (itself derived from
    ``settings.LOCAL_DATA_ROOT``, a machine-global root shared across every
    worktree/checkout -- see PR #718) and only falls back to a legacy
    ``_REPO_ROOT``-relative path. Patching ``_REPO_ROOT`` alone therefore
    only redirects the fallback candidate -- on any machine with a real
    ``quant_platform.db`` already present at ``settings.LOCAL_DATA_ROOT``
    (e.g. ``~/.stockpy_local/quant_platform.db``), the primary candidate
    still resolves to that real, present file and the "missing" simulation
    silently fails to hide it. Both tests below also patch
    ``db_config.resolve_database_url`` directly (patched on ``db_config``
    itself, since the check imports it lazily inside the function body),
    mirroring the same isolation pattern ``TestNoStrayDatabaseFiles`` uses
    for the sibling check below.
    """

    def test_passes_when_db_present(self, tmp_path):
        """A non-zero-byte file at the expected path → PASS."""
        from scripts.preflight_check import check_db_exists
        db = tmp_path / "quant_platform.db"
        # Write enough bytes that ``st_size > 0`` is satisfied.
        db.write_bytes(b"SQLite" + b"\x00" * 100)
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch("db_config.resolve_database_url", return_value=f"sqlite:///{db}"):
            r = check_db_exists()
        assert r.passed

    def test_fails_when_missing(self, tmp_path):
        """No database file → FAIL with "not found" in the reason.

        Both the primary (``db_config.resolve_database_url``) and legacy
        (``_REPO_ROOT``-relative) candidates are redirected into ``tmp_path``
        -- which has no DB -- so the real repo/machine database (wherever
        ``settings.LOCAL_DATA_ROOT`` actually points on this host) cannot
        interfere with this failure test.
        """
        from scripts.preflight_check import check_db_exists
        missing_db = tmp_path / "quant_platform.db"  # deliberately never created
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch("db_config.resolve_database_url", return_value=f"sqlite:///{missing_db}"):
            r = check_db_exists()
        assert not r.passed
        assert "not found" in r.reason


# ---------------------------------------------------------------------------
# paper_trading_duration
# ---------------------------------------------------------------------------

class TestPaperTradingDuration:
    """Paper trading must have run for at least 90 days before go-live."""

    def test_passes_sufficient_duration(self, tmp_path):
        """100 days of paper trading with a 90-day requirement → PASS."""
        from scripts.preflight_check import check_paper_trading_duration
        start = (date.today() - timedelta(days=100)).isoformat()
        s = _settings(tmp_path, PAPER_TRADING_START_DATE=start)
        with patch("scripts.preflight_check.settings", s):
            r = check_paper_trading_duration(min_days=90)
        assert r.passed
        assert "100 days" in r.reason or "≥ 90" in r.reason

    def test_fails_insufficient_duration(self, tmp_path):
        """30 days of paper trading with a 90-day requirement → FAIL.

        The reason must mention the elapsed days so the operator can calculate
        when they will become eligible without doing the arithmetic manually.
        """
        from scripts.preflight_check import check_paper_trading_duration
        start = (date.today() - timedelta(days=30)).isoformat()
        s = _settings(tmp_path, PAPER_TRADING_START_DATE=start)
        with patch("scripts.preflight_check.settings", s):
            r = check_paper_trading_duration(min_days=90)
        assert not r.passed
        assert "30 days" in r.reason

    def test_fails_missing_start_date(self, tmp_path):
        """``PAPER_TRADING_START_DATE`` not set → FAIL (cannot measure duration).

        We treat this as a failure rather than a skip so the operator is forced
        to acknowledge when paper trading started — a key pre-condition for
        go-live readiness.
        """
        from scripts.preflight_check import check_paper_trading_duration
        s = _settings(tmp_path, PAPER_TRADING_START_DATE=None)
        with patch("scripts.preflight_check.settings", s):
            r = check_paper_trading_duration()
        assert not r.passed
        assert "PAPER_TRADING_START_DATE" in r.reason

    def test_fails_invalid_date_format(self, tmp_path):
        """A non-ISO date string → FAIL with "Invalid" or "format" in the reason.

        ``date.fromisoformat`` raises ``ValueError`` on malformed strings;
        the check must catch this and return a FAIL rather than propagating.
        """
        from scripts.preflight_check import check_paper_trading_duration
        s = _settings(tmp_path, PAPER_TRADING_START_DATE="not-a-date")
        with patch("scripts.preflight_check.settings", s):
            r = check_paper_trading_duration()
        assert not r.passed
        assert "Invalid" in r.reason or "format" in r.reason.lower()


# ---------------------------------------------------------------------------
# validation_reports
# ---------------------------------------------------------------------------

class TestValidationReports:
    """All strategy validation summaries must be deployable and recent (< 30 d).

    Since 2026-11-21 these registry rules belong to the research view
    (``_judge_validation_summaries``, shown by the warning-only
    ``check_validation_reports_research``); the blocking
    ``check_validation_reports`` judges only main_pipeline
    (``TestValidationReportsTradingScope``). The rules are unchanged, so the
    tests import the judge under its old local name.

    The judge defaults to ``registered_only=True`` (judge
    only ``STRATEGY_REGISTRY`` strategies). These tests are about the
    judge-every-file behavior (``registered_only=False``), so they pass it
    explicitly and never depend on the real registry; the registered-only
    behavior is covered by ``TestValidationReportsRegisteredOnly``.
    """

    def test_passes_with_fresh_deployable_report(self, tmp_path):
        """A single deployable, today-dated report → PASS."""
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        reports_dir = tmp_path / "reports"
        reports_dir.mkdir()
        summary = {
            "strategy_id": "spy_bh",
            "deployable": True,
            "pbo": 0.3,
            "dsr": 0.97,
            "sharpe": 0.8,
            "max_drawdown": 0.18,
            "report_date": date.today().isoformat(),
        }
        (reports_dir / "spy_bh_validation_summary.json").write_text(
            json.dumps(summary), encoding="utf-8"
        )
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_validation_reports(max_age_days=30, registered_only=False)
        assert r.passed

    def test_fails_not_deployable(self, tmp_path):
        """``deployable=False`` → FAIL with the strategy name and reason."""
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        reports_dir = tmp_path / "reports"
        reports_dir.mkdir()
        summary = {
            "strategy_id": "bad_strat",
            "deployable": False,
            "report_date": date.today().isoformat(),
        }
        (reports_dir / "bad_strat_validation_summary.json").write_text(
            json.dumps(summary), encoding="utf-8"
        )
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_validation_reports(registered_only=False)
        assert not r.passed
        assert "deployable=False" in r.reason

    def test_fails_stale_report(self, tmp_path):
        """A report dated 60 days ago with a 30-day max → FAIL.

        ISO date strings compare lexicographically for YYYY-MM-DD format, so
        the staleness check uses string comparison instead of date parsing —
        this test confirms that assumption holds.
        """
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        reports_dir = tmp_path / "reports"
        reports_dir.mkdir()
        stale_date = (date.today() - timedelta(days=60)).isoformat()
        summary = {
            "strategy_id": "stale_strat",
            "deployable": True,
            "report_date": stale_date,
        }
        (reports_dir / "stale_strat_validation_summary.json").write_text(
            json.dumps(summary), encoding="utf-8"
        )
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_validation_reports(max_age_days=30, registered_only=False)
        assert not r.passed
        assert "older than" in r.reason

    def test_fails_no_reports_dir(self, tmp_path):
        """Missing ``reports/`` directory → FAIL (no harness has been run)."""
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_validation_reports(registered_only=False)
        assert not r.passed


class TestValidationReportsRegisteredOnly:
    """``registered_only=True`` (the default) judges only STRATEGY_REGISTRY
    strategies, so summaries left behind by archived strategies stop failing
    the gate. An unavailable or empty registry fails closed (judges every file
    and says so), so a broken import can never silently turn the gate green."""

    _REGISTRY_UNAVAILABLE = "strategy registry unavailable ("
    _JUDGED_EVERY_FILE = "); judged every summary file instead"

    @staticmethod
    def _write(reports_dir, sid, *, deployable=True, age_days=0):
        reports_dir.mkdir(exist_ok=True)
        summary = {
            "strategy_id": sid,
            "deployable": deployable,
            "report_date": (date.today() - timedelta(days=age_days)).isoformat(),
        }
        (reports_dir / f"{sid}_validation_summary.json").write_text(
            json.dumps(summary), encoding="utf-8"
        )

    @staticmethod
    def _write_raw(reports_dir, file_id, text):
        """Write ``<file_id>_validation_summary.json`` with arbitrary text."""
        reports_dir.mkdir(exist_ok=True)
        (reports_dir / f"{file_id}_validation_summary.json").write_text(
            text, encoding="utf-8"
        )

    @staticmethod
    def _run(tmp_path, registry, **kwargs):
        """Run the check against ``tmp_path`` with ``STRATEGY_REGISTRY`` patched."""
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch("scripts.refresh_validations.STRATEGY_REGISTRY", registry):
            return check_validation_reports(**kwargs)

    def test_orphan_report_ignored_when_registered_only(self, tmp_path):
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        reports = tmp_path / "reports"
        self._write(reports, "live_strat")
        self._write(reports, "archived_strat", deployable=False, age_days=90)
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch("scripts.refresh_validations.STRATEGY_REGISTRY", {"live_strat": None}):
            r = check_validation_reports(registered_only=True)
        assert r.passed, r.reason

    def test_default_is_registered_only(self, tmp_path):
        """No flag at all -> registered-only: the archived orphan is ignored."""
        reports = tmp_path / "reports"
        self._write(reports, "live_strat")
        self._write(reports, "archived_strat", deployable=False, age_days=90)
        r = self._run(tmp_path, {"live_strat": None})
        assert r.passed, r.reason
        assert "archived_strat" not in r.reason

    def test_orphan_report_still_fails_when_not_registered_only(self, tmp_path):
        """``registered_only=False`` judges every file, orphan included, and
        never consults the registry."""
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        reports = tmp_path / "reports"
        self._write(reports, "live_strat")
        self._write(reports, "archived_strat", deployable=False)
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_validation_reports(registered_only=False)
        assert not r.passed
        assert "archived_strat" in r.reason

    def test_registered_strategy_failures_still_reported(self, tmp_path):
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        reports = tmp_path / "reports"
        self._write(reports, "live_strat", deployable=False, age_days=60)
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch("scripts.refresh_validations.STRATEGY_REGISTRY", {"live_strat": None}):
            r = check_validation_reports(registered_only=True)
        assert not r.passed
        assert "live_strat: deployable=False" in r.reason
        assert "older than" in r.reason

    def test_registered_strategy_without_report_fails_closed(self, tmp_path):
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        reports = tmp_path / "reports"
        self._write(reports, "live_strat")
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch("scripts.refresh_validations.STRATEGY_REGISTRY",
                   {"live_strat": None, "new_strat": None}):
            r = check_validation_reports(registered_only=True)
        assert not r.passed
        assert "new_strat: no validation report" in r.reason

    # -- registry unavailable: fail closed --------------------------------

    def test_empty_registry_fails_closed_even_when_every_file_is_fine(self, tmp_path):
        """An empty registry must not make the gate vacuously green: every
        file is judged and the reason leads with the registry-unavailable text,
        even though the only report on disk is deployable and fresh."""
        reports = tmp_path / "reports"
        self._write(reports, "live_strat")
        r = self._run(tmp_path, {})
        assert not r.passed
        assert r.reason.startswith(
            "strategy registry unavailable (STRATEGY_REGISTRY is empty)"
            "; judged every summary file instead"
        )

    def test_empty_registry_still_judges_every_file(self, tmp_path):
        """With an empty registry the orphan is judged too (registry problem
        first, then the file problems)."""
        reports = tmp_path / "reports"
        self._write(reports, "live_strat")
        self._write(reports, "archived_strat", deployable=False)
        r = self._run(tmp_path, {})
        assert not r.passed
        assert r.reason.startswith(self._REGISTRY_UNAVAILABLE)
        assert "archived_strat: deployable=False" in r.reason

    def test_registry_import_failure_fails_closed(self, tmp_path):
        """If ``scripts.refresh_validations`` cannot be imported, judge every
        file, say why, and still list the per-file problems."""
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        reports = tmp_path / "reports"
        self._write(reports, "live_strat")
        self._write(reports, "archived_strat", deployable=False, age_days=90)
        # ``None`` in sys.modules makes ``import scripts.refresh_validations`` raise.
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch.dict(sys.modules, {"scripts.refresh_validations": None}):
            r = check_validation_reports(registered_only=True)
        assert not r.passed
        assert r.reason.startswith(self._REGISTRY_UNAVAILABLE)
        assert self._JUDGED_EVERY_FILE in r.reason
        # Unregistered-looking file is judged because the registry is unknown.
        assert "archived_strat: deployable=False" in r.reason
        assert "archived_strat: report is" in r.reason
        # The good file is judged too, but raises no problem of its own.
        assert "live_strat" not in r.reason.split(self._JUDGED_EVERY_FILE, 1)[1]

    def test_registry_import_failure_fails_even_when_every_file_is_fine(self, tmp_path):
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        reports = tmp_path / "reports"
        self._write(reports, "live_strat")
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch.dict(sys.modules, {"scripts.refresh_validations": None}):
            r = check_validation_reports()
        assert not r.passed
        assert r.reason.startswith(self._REGISTRY_UNAVAILABLE)

    # -- strategy id resolution -------------------------------------------

    _MISSING = object()

    @pytest.mark.parametrize("sid_value", [_MISSING, None, "", 123])
    def test_summary_without_usable_strategy_id_matched_by_file_name(
        self, tmp_path, sid_value
    ):
        """A summary whose ``strategy_id`` is missing / non-str / empty falls
        back to the file name minus ``_validation_summary.json``, so it counts
        as the registered ``macd_trend`` report (no "no validation report")."""
        reports = tmp_path / "reports"
        summary = {
            "deployable": True,
            "report_date": date.today().isoformat(),
        }
        if sid_value is not self._MISSING:
            summary["strategy_id"] = sid_value
        self._write_raw(reports, "macd_trend", json.dumps(summary))
        r = self._run(tmp_path, {"macd_trend": None})
        assert r.passed, r.reason

    def test_file_name_fallback_id_is_judged(self, tmp_path):
        """The file-name id is the one named in problems when the report fails."""
        reports = tmp_path / "reports"
        self._write_raw(
            reports, "macd_trend",
            json.dumps({"deployable": False, "report_date": date.today().isoformat()}),
        )
        r = self._run(tmp_path, {"macd_trend": None})
        assert not r.passed
        assert "macd_trend: deployable=False" in r.reason
        assert "macd_trend: no validation report" not in r.reason

    def test_file_name_fallback_orphan_is_ignored(self, tmp_path):
        """A strategy_id-less summary whose file-name id is unregistered is an orphan."""
        reports = tmp_path / "reports"
        self._write(reports, "live_strat")
        self._write_raw(
            reports, "old_options",
            json.dumps({"deployable": False, "report_date": "2020-01-01"}),
        )
        r = self._run(tmp_path, {"live_strat": None})
        assert r.passed, r.reason

    # -- parse failures ---------------------------------------------------

    def test_corrupt_orphan_is_skipped(self, tmp_path):
        """An unparseable file whose file-name id is not registered is skipped,
        so a broken archived summary cannot fail the gate."""
        reports = tmp_path / "reports"
        self._write(reports, "live_strat")
        self._write_raw(reports, "archived_strat", "{not valid json")
        r = self._run(tmp_path, {"live_strat": None})
        assert r.passed, r.reason
        assert "could not parse" not in r.reason

    def test_corrupt_registered_file_reported_once(self, tmp_path):
        """A corrupt file for a registered id is a parse problem and is NOT
        also reported as a missing report."""
        reports = tmp_path / "reports"
        self._write_raw(reports, "live_strat", "{not valid json")
        r = self._run(tmp_path, {"live_strat": None})
        assert not r.passed
        assert "live_strat: could not parse" in r.reason
        assert "live_strat: no validation report" not in r.reason
        assert r.reason.count("live_strat: could not parse") == 1

    @pytest.mark.parametrize(
        "payload", ["[1, 2, 3]", '"just a string"', "null", "42"],
        ids=["list", "string", "null", "number"],
    )
    def test_non_dict_json_for_registered_id_is_a_parse_problem(
        self, tmp_path, payload
    ):
        """Valid JSON that is not an object cannot be a summary: for a
        registered id it is a parse problem (and not also "no validation report")."""
        reports = tmp_path / "reports"
        self._write_raw(reports, "live_strat", payload)
        r = self._run(tmp_path, {"live_strat": None})
        assert not r.passed
        assert "live_strat: could not parse" in r.reason
        assert "live_strat: no validation report" not in r.reason

    def test_non_dict_json_for_orphan_is_skipped(self, tmp_path):
        reports = tmp_path / "reports"
        self._write(reports, "live_strat")
        self._write_raw(reports, "archived_strat", "[1, 2, 3]")
        r = self._run(tmp_path, {"live_strat": None})
        assert r.passed, r.reason

    def test_parse_failure_message_unchanged_outside_registered_mode(self, tmp_path):
        """``registered_only=False`` keeps the original ``<filename>: could not
        parse`` message."""
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        reports = tmp_path / "reports"
        self._write_raw(reports, "live_strat", "{not valid json")
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_validation_reports(registered_only=False)
        assert not r.passed
        assert "live_strat_validation_summary.json: could not parse" in r.reason

    # -- PASS reason ------------------------------------------------------

    def test_pass_reason_reports_judged_and_ignored_counts(self, tmp_path):
        """1 registered + 2 orphans -> judged count 1, ignored count 2."""
        reports = tmp_path / "reports"
        self._write(reports, "live_strat")
        self._write(reports, "archived_a", deployable=False)
        self._write(reports, "archived_b", age_days=90)
        r = self._run(tmp_path, {"live_strat": None})
        assert r.passed, r.reason
        assert "All 1 registered" in r.reason
        assert "2 unregistered" in r.reason
        assert r.reason == (
            "All 1 registered strategy report(s) are deployable and recent "
            "(2 unregistered summary file(s) ignored)"
        )

    def test_pass_reason_counts_only_judged_files(self, tmp_path):
        """Two registered reports + no orphans -> judged 2, ignored 0 (the
        judged count is files evaluated, not files on disk)."""
        reports = tmp_path / "reports"
        self._write(reports, "live_a")
        self._write(reports, "live_b")
        r = self._run(tmp_path, {"live_a": None, "live_b": None})
        assert r.passed, r.reason
        assert "All 2 registered strategy report(s)" in r.reason
        assert "(0 unregistered summary file(s) ignored)" in r.reason

    def test_pass_reason_outside_registered_mode(self, tmp_path):
        from scripts.preflight_check import _judge_validation_summaries as check_validation_reports
        reports = tmp_path / "reports"
        self._write(reports, "strat_a")
        self._write(reports, "strat_b")
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_validation_reports(registered_only=False)
        assert r.passed, r.reason
        assert r.reason == "All 2 strategy report(s) are deployable and recent"


def _pin_v0_settings(monkeypatch):
    """Pin the live paper-rules settings to V0 (all rules off, raw HMM) so the
    trading-scope check never depends on a machine's .env."""
    from scripts import preflight_check as pc
    for key, value in (
        ("HMM_REGIME_CALIBRATION_ENABLED", False),
        ("PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", 0),
        ("PAPER_PIPELINE_MAX_POSITIONS_PER_SECTOR", 0),
        ("PAPER_PIPELINE_ATR_STOP_MULTIPLE", 0.0),
        ("PAPER_PIPELINE_MAX_RUNUP_20D", 0.0),
        ("PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS", 0),
        ("PAPER_PIPELINE_PROBE_WEIGHT", 0.0),
    ):
        monkeypatch.setattr(pc.settings, key, value, raising=False)


def _write_family(tmp_path, **kwargs):
    """reports/paper_rules_family_validation_summary.json in the real shape
    (tests/test_validation_owner.py::_write), dated today."""
    from tests.test_validation_owner import _write
    reports = tmp_path / "reports"
    reports.mkdir(exist_ok=True)
    kwargs.setdefault("report_date", date.today())
    return _write(reports, **kwargs)


def _write_research(tmp_path, sid, *, deployable=True, age_days=0):
    reports = tmp_path / "reports"
    reports.mkdir(exist_ok=True)
    (reports / f"{sid}_validation_summary.json").write_text(json.dumps({
        "strategy_id": sid, "deployable": deployable,
        "report_date": (date.today() - timedelta(days=age_days)).isoformat(),
    }), encoding="utf-8")


class TestValidationReportsTradingScope:
    """``validation_reports`` (blocking) judges only main_pipeline, the one
    strategy that places orders, via execution/validation_owner.py; every other
    registered validation is the warning-only ``validation_reports_research``.
    Before 2026-11-21 one honest research FAIL kept the go-live gate red forever."""

    REGISTRY = {"paper_rules_family": None, "research_a": None, "research_b": None}

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch, tmp_path):
        _pin_v0_settings(monkeypatch)
        monkeypatch.setattr("scripts.preflight_check._REPO_ROOT", tmp_path)
        monkeypatch.setattr("scripts.refresh_validations.STRATEGY_REGISTRY", dict(self.REGISTRY))

    def test_passes_when_live_variant_passes_despite_research_fails(self, tmp_path):
        from scripts.preflight_check import check_validation_reports, check_validation_reports_research
        _write_family(tmp_path)
        for i in range(20):
            _write_research(tmp_path, f"research_{i}", deployable=False)
        _write_research(tmp_path, "research_a", deployable=False)
        _write_research(tmp_path, "research_b", age_days=90)
        r = check_validation_reports()
        assert r.passed, r.reason
        assert "variant V0" in r.reason
        research = check_validation_reports_research()
        assert research.passed and research.warning
        assert "research_a: deployable=False" in research.reason
        assert "research_b: report is" in research.reason
        assert "not blocking" in research.reason

    def test_fails_when_family_passes_but_live_variant_fails(self, tmp_path):
        from scripts.preflight_check import check_validation_reports
        _write_family(tmp_path, overrides={"V0": {"dsr": 0.4}})
        r = check_validation_reports()
        assert not r.passed
        assert r.reason.startswith("main_pipeline")
        assert "fails on its own" in r.reason

    def test_fails_closed_without_the_family_report(self, tmp_path):
        from scripts.preflight_check import check_validation_reports
        r = check_validation_reports()
        assert not r.passed and "not found" in r.reason

    def test_fails_on_unmatched_live_config(self, tmp_path, monkeypatch):
        from scripts import preflight_check as pc
        _write_family(tmp_path)
        monkeypatch.setattr(pc.settings, "PAPER_PIPELINE_MAX_NEW_ENTRIES_PER_DAY", 7, raising=False)
        r = pc.check_validation_reports()
        assert not r.passed and "matches no pre-registered variant" in r.reason

    def test_fails_closed_when_registry_unimportable(self, tmp_path):
        from scripts.preflight_check import check_validation_reports
        _write_family(tmp_path)
        with patch.dict("sys.modules", {"scripts.refresh_validations": None}):
            r = check_validation_reports()
        assert not r.passed and r.reason.startswith("strategy registry unavailable (")

    def test_fails_when_owner_not_registered(self, tmp_path, monkeypatch):
        from scripts.preflight_check import check_validation_reports
        _write_family(tmp_path)
        monkeypatch.setattr("scripts.refresh_validations.STRATEGY_REGISTRY", {"research_a": None})
        r = check_validation_reports()
        assert not r.passed and "not in STRATEGY_REGISTRY" in r.reason

    def test_research_clean_has_no_warning_but_discloses_unowned_sources(self, tmp_path):
        from scripts.preflight_check import check_validation_reports_research
        _write_family(tmp_path)
        _write_research(tmp_path, "research_a")
        _write_research(tmp_path, "research_b")
        r = check_validation_reports_research()
        assert r.passed and not r.warning, r.reason
        assert "no validation owner" in r.reason and "Robinhood" in r.reason

    def test_research_reason_prints_no_derived_count(self, tmp_path):
        """A parse error's text can contain '; ', so a count derived from the
        joined reason would be wrong (CONSTRAINT #4): no number is printed,
        every problem is still listed."""
        from scripts.preflight_check import check_validation_reports_research
        _write_family(tmp_path)
        _write_research(tmp_path, "research_a", deployable=False)
        (tmp_path / "reports" / "research_b_validation_summary.json").write_text("{bad; json; here", encoding="utf-8")
        r = check_validation_reports_research()
        assert r.warning
        assert r.reason.startswith("research/reference validation problems (")
        assert "research_a: deployable=False" in r.reason and "could not parse" in r.reason

    def test_research_never_blocks_exit_code(self, tmp_path):
        from scripts.preflight_check import check_validation_reports_research
        r = check_validation_reports_research()  # nothing on disk at all
        assert r.passed and r.warning

    def test_research_is_in_all_checks_and_advisory_skip(self):
        from scripts.preflight_check import ALL_CHECKS, _ADVISORY_AUTO_SKIP
        names = [fn.__name__.replace("check_", "") for fn in ALL_CHECKS]
        assert names.index("validation_reports_research") == names.index("validation_reports") + 1
        assert "validation_reports_research" in _ADVISORY_AUTO_SKIP


class TestSparseOosPathsNote:
    """``_sparse_oos_paths_note`` and its use in the research view: a
    ``deployable=False`` line gains `` (OOS paths valid 17/45)`` when the summary
    records that some CPCV paths had no measurable OOS Sharpe (the strategy was
    flat in them). Disclosure only: counts, never a verdict, and a summary
    without usable counts reads exactly as before."""

    REGISTRY = {"research_a": None}

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch, tmp_path):
        monkeypatch.setattr("scripts.preflight_check._REPO_ROOT", tmp_path)
        monkeypatch.setattr("scripts.refresh_validations.STRATEGY_REGISTRY", dict(self.REGISTRY))

    @staticmethod
    def _write(tmp_path, sid="research_a", *, deployable=False, age_days=0, **extra):
        reports = tmp_path / "reports"
        reports.mkdir(exist_ok=True)
        payload = {
            "strategy_id": sid, "deployable": deployable,
            "report_date": (date.today() - timedelta(days=age_days)).isoformat(),
            **extra,
        }
        (reports / f"{sid}_validation_summary.json").write_text(json.dumps(payload), encoding="utf-8")

    # -- the helper itself ---------------------------------------------------

    @pytest.mark.parametrize("total,valid,expected", [
        (45, 17, " (OOS paths valid 17/45)"),
        (45, 0, " (OOS paths valid 0/45)"),
        (45, 44, " (OOS paths valid 44/45)"),
        (10, 7, " (OOS paths valid 7/10)"),
    ])
    def test_sparse_counts_give_the_note(self, total, valid, expected):
        from scripts.preflight_check import _sparse_oos_paths_note
        assert _sparse_oos_paths_note({"oos_paths_total": total, "oos_paths_valid": valid}) == expected

    @pytest.mark.parametrize("data", [
        {},                                                        # an older summary: keys missing
        {"oos_paths_total": None, "oos_paths_valid": None},        # recorded as "not recorded"
        {"oos_paths_total": 45},                                   # one key only
        {"oos_paths_valid": 17},
        {"oos_paths_total": 45, "oos_paths_valid": None},
        {"oos_paths_total": None, "oos_paths_valid": 17},
        {"oos_paths_total": 45, "oos_paths_valid": 45},            # every path valid: nothing to disclose
        {"oos_paths_total": 0, "oos_paths_valid": 0},              # nothing evaluated
        {"oos_paths_total": 45, "oos_paths_valid": 50},            # valid > total is inconsistent
        {"oos_paths_total": 45, "oos_paths_valid": -1},            # negative
        {"oos_paths_total": -5, "oos_paths_valid": -10},
        {"oos_paths_total": "45", "oos_paths_valid": "17"},        # strings
        {"oos_paths_total": 45, "oos_paths_valid": "17"},
        {"oos_paths_total": True, "oos_paths_valid": False},       # bool is an int, but not a count
        {"oos_paths_total": 45, "oos_paths_valid": False},
        {"oos_paths_total": True, "oos_paths_valid": 0},
        {"oos_paths_total": 45.0, "oos_paths_valid": 17.0},        # floats
        {"oos_paths_total": 45, "oos_paths_valid": 17.5},
        {"oos_paths_total": [45], "oos_paths_valid": [17]},
        {"oos_paths_total": {"n": 45}, "oos_paths_valid": {"n": 17}},
    ])
    def test_unusable_or_complete_counts_add_nothing_and_never_raise(self, data):
        from scripts.preflight_check import _sparse_oos_paths_note
        assert _sparse_oos_paths_note(data) == ""

    # -- the research view ---------------------------------------------------

    def test_deployable_false_line_shows_the_note(self, tmp_path):
        from scripts.preflight_check import _judge_validation_summaries_detail
        self._write(tmp_path, oos_paths_total=45, oos_paths_valid=17)
        result, upkeep = _judge_validation_summaries_detail()
        assert not result.passed
        assert result.reason == "research_a: deployable=False (OOS paths valid 17/45)"
        assert upkeep == []  # a disclosure is not an upkeep problem

    @pytest.mark.parametrize("extra", [
        {},
        {"oos_paths_total": None, "oos_paths_valid": None},
        {"oos_paths_total": 45, "oos_paths_valid": 45},
        {"oos_paths_total": "45", "oos_paths_valid": "17"},
        {"oos_paths_total": True, "oos_paths_valid": False},
        {"oos_paths_total": 45, "oos_paths_valid": 50},
    ])
    def test_summary_without_usable_counts_is_byte_for_byte_unchanged(self, tmp_path, extra):
        from scripts.preflight_check import _judge_validation_summaries_detail
        self._write(tmp_path, **extra)
        result, upkeep = _judge_validation_summaries_detail()
        assert not result.passed
        assert result.reason == "research_a: deployable=False"
        assert upkeep == []

    def test_deployable_summary_is_unaffected_by_sparse_counts(self, tmp_path):
        """The note rides only on a ``deployable=False`` line: a passing strategy
        stays passing, with the same message as without the counts."""
        from scripts.preflight_check import _judge_validation_summaries_detail
        self._write(tmp_path, deployable=True)
        plain, _ = _judge_validation_summaries_detail()
        self._write(tmp_path, deployable=True, oos_paths_total=45, oos_paths_valid=17)
        sparse, _ = _judge_validation_summaries_detail()
        assert plain.passed and sparse.passed
        assert sparse.reason == plain.reason
        assert "OOS paths" not in sparse.reason

    def test_note_is_not_attached_to_the_stale_line_and_stale_stays_upkeep(self, tmp_path):
        from scripts.preflight_check import _judge_validation_summaries_detail
        self._write(tmp_path, age_days=60, oos_paths_total=45, oos_paths_valid=17)
        stale = (date.today() - timedelta(days=60)).isoformat()
        result, upkeep = _judge_validation_summaries_detail(max_age_days=30)
        assert result.reason == (
            f"research_a: deployable=False (OOS paths valid 17/45); "
            f"research_a: report is {stale} (older than 30d)"
        )
        assert upkeep == [f"research_a: report is {stale} (older than 30d)"]

    def test_each_strategy_carries_its_own_note(self, tmp_path, monkeypatch):
        from scripts.preflight_check import _judge_validation_summaries_detail
        monkeypatch.setattr("scripts.refresh_validations.STRATEGY_REGISTRY",
                            {"research_a": None, "research_b": None, "research_c": None})
        self._write(tmp_path, "research_a", oos_paths_total=45, oos_paths_valid=17)
        self._write(tmp_path, "research_b")
        self._write(tmp_path, "research_c", oos_paths_total=10, oos_paths_valid=0)
        result, _ = _judge_validation_summaries_detail()
        assert sorted(result.reason.split("; ")) == [
            "research_a: deployable=False (OOS paths valid 17/45)",
            "research_b: deployable=False",
            "research_c: deployable=False (OOS paths valid 0/10)",
        ]

    def test_research_check_line_shows_the_note_and_stays_a_warning(self, tmp_path):
        from scripts.preflight_check import check_validation_reports_research
        self._write(tmp_path, oos_paths_total=45, oos_paths_valid=17)
        r = check_validation_reports_research()
        assert r.passed and r.warning  # never blocks
        assert "research_a: deployable=False (OOS paths valid 17/45)" in r.reason

    def test_research_check_reason_without_counts_is_exactly_the_old_text(self, tmp_path):
        from scripts.preflight_check import _UNOWNED_ORDER_SOURCES_NOTE, check_validation_reports_research
        self._write(tmp_path)
        r = check_validation_reports_research()
        assert r.passed and r.warning
        assert r.reason == (
            "research/reference validation problems (these strategies route no orders; "
            f"not blocking): research_a: deployable=False. {_UNOWNED_ORDER_SOURCES_NOTE}"
        )

    def test_summary_written_by_a_real_report_feeds_the_note(self, tmp_path):
        """Producer/consumer contract: the keys ``ValidationReport.to_summary_dict()``
        writes are the keys the research check reads (a renamed key on either side
        would silently drop the note)."""
        import numpy as np
        from scripts.preflight_check import check_validation_reports_research
        from validation.harness import ValidationReport

        def _summary(**overrides):
            report = ValidationReport(
                name="research_a", start_date="2020-01-01", end_date="2024-12-31",
                sharpe=1.0, sortino=1.0, calmar=1.0, max_dd=0.1, turnover=0.05,
                hit_rate=0.55, avg_trade_pct=0.001, dsr=0.5, pbo=0.2, bias_report={},
                walk_forward_60_40=1.0, walk_forward_70_30=1.0, walk_forward_80_20=1.0,
                distribution=np.array([1.0, 1.1]), paths=[], n_trials=10, **overrides,
            )
            assert report.deployable is False  # DSR 0.5 fails its gate
            return report.to_summary_dict()

        reports = tmp_path / "reports"
        reports.mkdir()
        dest = reports / "research_a_validation_summary.json"

        dest.write_text(json.dumps(_summary(oos_paths_total=45, oos_paths_valid=17)), encoding="utf-8")
        assert "research_a: deployable=False (OOS paths valid 17/45)" in check_validation_reports_research().reason

        dest.write_text(json.dumps(_summary()), encoding="utf-8")  # counts not recorded -> None
        reason = check_validation_reports_research().reason
        assert "research_a: deployable=False." in reason and "OOS paths" not in reason


class TestValidationReportsFireAlert:
    """fire_alert=True: a FAIL of the trading-scope check sends one CRITICAL
    alert (dedup_key validation_reports_missing); the research line sends a
    WARNING (its own dedup_key) only for upkeep problems -- stale, missing,
    unparseable -- never for an honest deployable=False. fire_alert=False
    (the default) never dispatches."""

    REGISTRY = {"paper_rules_family": None, "research_a": None}

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch, tmp_path):
        _pin_v0_settings(monkeypatch)
        monkeypatch.setattr("scripts.preflight_check._REPO_ROOT", tmp_path)
        monkeypatch.setattr("scripts.refresh_validations.STRATEGY_REGISTRY", dict(self.REGISTRY))

    def test_fire_alert_false_never_dispatches_even_on_fail(self, tmp_path):
        from scripts.preflight_check import check_validation_reports
        calls = []
        r = check_validation_reports(fire_alert=False, send_alert_fn=calls.append)
        assert not r.passed
        assert calls == []

    def test_fire_alert_true_dispatches_critical_on_fail(self, tmp_path):
        from scripts.preflight_check import check_validation_reports
        _write_family(tmp_path, deployable=False)
        calls = []

        def fake_send(level, message, **kwargs):
            calls.append((level, message, kwargs))

        r = check_validation_reports(fire_alert=True, send_alert_fn=fake_send)
        assert not r.passed
        assert len(calls) == 1
        level, message, kwargs = calls[0]
        assert level == "CRITICAL"
        assert "main_pipeline" in message
        assert kwargs.get("dedup_key") == "validation_reports_missing"

    def test_fire_alert_true_does_not_dispatch_on_pass(self, tmp_path):
        from scripts.preflight_check import check_validation_reports
        _write_family(tmp_path)
        calls = []
        r = check_validation_reports(fire_alert=True, send_alert_fn=calls.append)
        assert r.passed, r.reason
        assert calls == []

    def test_raising_send_alert_fn_does_not_break_check_verdict(self, tmp_path):
        from scripts.preflight_check import check_validation_reports

        def raising_send(*a, **k):
            raise RuntimeError("alert channel down")

        r = check_validation_reports(fire_alert=True, send_alert_fn=raising_send)
        assert not r.passed  # verdict unaffected by the alert failure

    def test_research_upkeep_problem_sends_one_warning(self, tmp_path):
        from scripts.preflight_check import check_validation_reports_research
        _write_family(tmp_path)
        _write_research(tmp_path, "research_a", age_days=90)
        calls = []

        def fake_send(level, message, **kwargs):
            calls.append((level, message, kwargs))

        r = check_validation_reports_research(fire_alert=True, send_alert_fn=fake_send)
        assert r.passed and r.warning
        assert len(calls) == 1
        assert calls[0][0] == "WARNING"
        assert calls[0][2]["dedup_key"] == "validation_reports_research_upkeep"
        assert "research_a: report is" in calls[0][1]

    def test_research_honest_fail_never_alerts(self, tmp_path):
        from scripts.preflight_check import check_validation_reports_research
        _write_family(tmp_path)
        _write_research(tmp_path, "research_a", deployable=False)
        calls = []
        r = check_validation_reports_research(fire_alert=True, send_alert_fn=calls.append)
        assert r.warning and "research_a: deployable=False" in r.reason
        assert calls == []

    @pytest.mark.parametrize("fire_alerts", [True, False])
    def test_run_checks_threads_fire_alerts_flag(self, tmp_path, fire_alerts):
        """run_checks(fire_alerts=...) must reach both validation checks.

        The stubs are named exactly like the real checks because ``run_checks``
        routes on ``fn.__name__.replace("check_", "")`` -- another name would
        skip the ``fire_alert=`` kwarg and pass for the wrong reason.
        """
        from scripts.preflight_check import run_checks, CheckResult
        captured = {}

        def check_validation_reports(fire_alert=None):
            captured["validation_reports"] = fire_alert
            return CheckResult("validation_reports", True, "stub")

        def check_validation_reports_research(fire_alert=None):
            captured["validation_reports_research"] = fire_alert
            return CheckResult("validation_reports_research", True, "stub")

        # ADVISORY_ONLY defaults to True, which would auto-skip both checks.
        s = _settings(tmp_path, ADVISORY_ONLY=False)
        with patch("scripts.preflight_check.settings", s):
            with patch("scripts.preflight_check.ALL_CHECKS",
                       [check_validation_reports, check_validation_reports_research]):
                run_checks(fire_alerts=fire_alerts) if fire_alerts else run_checks()
        assert captured == {"validation_reports": fire_alerts,
                            "validation_reports_research": fire_alerts}


class TestValidationStalenessOnlyFlag:
    """``main(["--validation-staleness-only"])`` runs the two validation checks
    directly -- bypassing both ``run_checks``'s ADVISORY_ONLY auto-skip and the
    rest of ``ALL_CHECKS`` -- and always fires alerts. ``deploy/crontab.txt``'s
    daily cron job depends on it. The exit code follows the trading-scope check
    only; the research line is shown (and alerts on upkeep problems) but never
    changes the exit code.
    """

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch, tmp_path):
        _pin_v0_settings(monkeypatch)
        monkeypatch.setattr("scripts.preflight_check._REPO_ROOT", tmp_path)
        monkeypatch.setattr("scripts.refresh_validations.STRATEGY_REGISTRY",
                            {"paper_rules_family": None})

    def _alerts(self):
        calls = []
        return calls, patch("observability.alerts.send_alert",
                            side_effect=lambda *a, **kw: calls.append((a, kw)))

    def test_exits_0_on_pass(self, tmp_path):
        from scripts.preflight_check import main
        _write_family(tmp_path)
        assert main(["--validation-staleness-only"]) == 0

    def test_exits_1_on_fail(self, tmp_path):
        from scripts.preflight_check import main
        _write_family(tmp_path, deployable=False)
        assert main(["--validation-staleness-only"]) == 1

    def test_exits_1_on_stale_family_report(self, tmp_path):
        from scripts.preflight_check import main
        _write_family(tmp_path, report_date=date.today() - timedelta(days=45))
        assert main(["--validation-staleness-only"]) == 1

    def test_fires_alert_on_fail_without_needing_fire_alerts_flag(self, tmp_path):
        """Always fire_alert=True -- a scheduled cron invocation shouldn't need
        to also remember to pass the separate --fire-alerts flag."""
        from scripts.preflight_check import main
        _write_family(tmp_path, deployable=False)
        calls, patcher = self._alerts()
        with patcher:
            main(["--validation-staleness-only"])
        assert [c[0][0] for c in calls] == ["CRITICAL"]

    def test_does_not_fire_alert_on_pass(self, tmp_path):
        from scripts.preflight_check import main
        _write_family(tmp_path)
        calls, patcher = self._alerts()
        with patcher:
            main(["--validation-staleness-only"])
        assert calls == []

    def test_research_problems_never_change_exit_code(self, tmp_path, monkeypatch):
        """A stale registered research validation warns (WARNING alert) and an
        unregistered orphan is ignored, but the exit code stays 0."""
        from scripts.preflight_check import main
        monkeypatch.setattr("scripts.refresh_validations.STRATEGY_REGISTRY",
                            {"paper_rules_family": None, "research_a": None})
        _write_family(tmp_path)
        _write_research(tmp_path, "research_a", age_days=90)
        _write_research(tmp_path, "archived_strat", deployable=False, age_days=90)
        calls, patcher = self._alerts()
        with patcher:
            code = main(["--validation-staleness-only"])
        assert code == 0
        assert [c[0][0] for c in calls] == ["WARNING"]
        assert "archived_strat" not in calls[0][0][1]

    def test_bypasses_advisory_only_auto_skip(self, tmp_path, monkeypatch):
        """The full go-live gate auto-skips validation_reports when
        ADVISORY_ONLY=True; this flag must not inherit that skip."""
        from scripts import preflight_check as pc
        _write_family(tmp_path, deployable=False)
        monkeypatch.setattr(pc.settings, "ADVISORY_ONLY", True, raising=False)
        assert pc.main(["--validation-staleness-only"]) == 1  # NOT auto-skipped to 0

    def test_ignores_skip_flag(self, tmp_path):
        """--skip validation_reports must not suppress this flag's check --
        it is an entirely separate code path from run_checks/ALL_CHECKS."""
        from scripts.preflight_check import main
        _write_family(tmp_path, deployable=False)
        assert main(["--validation-staleness-only", "--skip", "validation_reports"]) == 1

    def test_json_output_format(self, tmp_path, capsys):
        """Still one object (the shape this mode always printed); the research
        line is nested under ``research``."""
        from scripts.preflight_check import main
        _write_family(tmp_path)
        main(["--validation-staleness-only", "--json"])
        data = json.loads(capsys.readouterr().out)
        assert {k: data[k] for k in ("name", "passed", "warning")} == {
            "name": "validation_reports", "passed": True, "warning": False}
        assert data["research"]["name"] == "validation_reports_research"
        assert data["research"]["passed"] is True


# ---------------------------------------------------------------------------
# env_not_committed
# ---------------------------------------------------------------------------

class TestEnvNotCommitted:
    """Verify check_env_not_committed.

    The check locates ``.env`` at ``_REPO_ROOT / ".env"`` (same convention
    as check_env_no_duplicate_keys below) and shells out to
    ``git ls-files --error-unmatch .env`` to determine whether it's tracked.
    ``subprocess.run`` is patched directly (the function does ``import
    subprocess`` locally inside its body, which still binds the same module
    object ``unittest.mock.patch("subprocess.run", ...)`` patches).
    """

    def _write_env(self, tmp_path) -> None:
        (tmp_path / ".env").write_text("FRED_API_KEY=abc\n", encoding="utf-8")

    def test_missing_env_fails(self, tmp_path):
        """No .env at all -> FAIL (not this check's job to skip silently)."""
        from scripts.preflight_check import check_env_not_committed
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_env_not_committed()
        assert r.passed is False
        assert ".env file not found" in r.reason

    def test_tracked_env_fails(self, tmp_path):
        """git ls-files exit 0 (found in index) -> FAIL, tracked."""
        from scripts.preflight_check import check_env_not_committed
        self._write_env(tmp_path)
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch("subprocess.run", return_value=MagicMock(returncode=0)):
            r = check_env_not_committed()
        assert r.passed is False
        assert "tracked by git" in r.reason

    def test_untracked_env_passes(self, tmp_path):
        """git ls-files nonzero exit (not found in index) -> PASS."""
        from scripts.preflight_check import check_env_not_committed
        self._write_env(tmp_path)
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch("subprocess.run", return_value=MagicMock(returncode=1)):
            r = check_env_not_committed()
        assert r.passed is True
        assert "not git-tracked" in r.reason

    def test_git_not_found_degrades_to_passed(self, tmp_path):
        """git missing from PATH -> skip sub-check silently, still PASS."""
        from scripts.preflight_check import check_env_not_committed
        self._write_env(tmp_path)
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch("subprocess.run", side_effect=FileNotFoundError("git not found")):
            r = check_env_not_committed()
        assert r.passed is True
        assert "not git-tracked" in r.reason

    def test_git_timeout_degrades_to_passed_not_committed_check(self, tmp_path):
        """2026-08 structural-timeout fix: a hung `git ls-files` call (now
        bounded at timeout=10) must degrade to the same 'skip sub-check,
        still PASS' fallback as the pre-existing FileNotFoundError branch,
        never raise/block preflight."""
        import subprocess
        from scripts.preflight_check import check_env_not_committed
        self._write_env(tmp_path)
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch("subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="git", timeout=10)):
            r = check_env_not_committed()
        assert r.passed is True
        assert "not git-tracked" in r.reason

    def test_subprocess_run_called_with_10_second_timeout(self, tmp_path):
        """Confirm the bounded 10s timeout is actually threaded into the
        subprocess.run call, not just documented."""
        from scripts.preflight_check import check_env_not_committed
        self._write_env(tmp_path)
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path), \
             patch("subprocess.run", return_value=MagicMock(returncode=1)) as mock_run:
            check_env_not_committed()
        assert mock_run.call_args.kwargs.get("timeout") == 10


# ---------------------------------------------------------------------------
# env_no_duplicate_keys
# ---------------------------------------------------------------------------

class TestEnvNoDuplicateKeys:
    """Verify check_env_no_duplicate_keys.

    The check locates ``.env`` at ``_REPO_ROOT / ".env"`` (same as
    check_env_not_committed), so tests patch ``_REPO_ROOT`` to a ``tmp_path``
    containing a fixture ``.env``.  It is warning-only and reports KEY NAMES
    (never values).
    """

    def _write_env(self, tmp_path, lines: str) -> None:
        (tmp_path / ".env").write_text(lines, encoding="utf-8")

    def test_warns_on_duplicate_key(self, tmp_path):
        """A .env with a repeated key → warning-level PASS naming the key."""
        from scripts.preflight_check import check_env_no_duplicate_keys
        self._write_env(
            tmp_path,
            "# header comment\n"
            "FRED_API_KEY=first\n"
            "SOME_FLAG=true\n"
            "FRED_API_KEY=second\n",
        )
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_env_no_duplicate_keys()
        assert r.passed  # warning, not blocking
        assert r.warning
        assert "FRED_API_KEY" in r.reason
        assert "SOME_FLAG" not in r.reason  # only the duplicate is named

    def test_reports_multiple_duplicates(self, tmp_path):
        """Multiple duplicate keys are all named in the reason (KEY NAMES only)."""
        from scripts.preflight_check import check_env_no_duplicate_keys
        self._write_env(
            tmp_path,
            "AAA=1\nBBB=1\nAAA=2\nCCC=1\nBBB=2\n",
        )
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_env_no_duplicate_keys()
        assert r.passed and r.warning
        assert "AAA" in r.reason
        assert "BBB" in r.reason
        assert "CCC" not in r.reason

    def test_does_not_leak_values(self, tmp_path):
        """The reason string must report KEY NAMES only — never the value."""
        from scripts.preflight_check import check_env_no_duplicate_keys
        secret = "super-secret-token-xyz"
        self._write_env(
            tmp_path,
            f"API_TOKEN=old\nAPI_TOKEN={secret}\n",
        )
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_env_no_duplicate_keys()
        assert "API_TOKEN" in r.reason
        assert secret not in r.reason

    def test_passes_on_clean_env(self, tmp_path):
        """A .env with no duplicates → PASS, no warning."""
        from scripts.preflight_check import check_env_no_duplicate_keys
        self._write_env(
            tmp_path,
            "# comment\nFRED_API_KEY=abc\nPAPER_TRADING=true\n\nDRY_RUN=false\n",
        )
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_env_no_duplicate_keys()
        assert r.passed
        assert not r.warning
        assert "No duplicate keys" in r.reason

    def test_ignores_comments_and_blanks(self, tmp_path):
        """Commented-out and blank lines never count as key definitions."""
        from scripts.preflight_check import check_env_no_duplicate_keys
        self._write_env(
            tmp_path,
            "KEY_A=1\n# KEY_A=commented-out\n\n   \n#KEY_A=also-commented\n",
        )
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_env_no_duplicate_keys()
        assert r.passed and not r.warning

    def test_missing_env_passes(self, tmp_path):
        """A missing .env → PASS (env_not_committed handles absence separately)."""
        from scripts.preflight_check import check_env_no_duplicate_keys
        # tmp_path has no .env
        with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
            r = check_env_no_duplicate_keys()
        assert r.passed
        assert not r.warning


# ---------------------------------------------------------------------------
# Key-rotation checks (Stage 3 — 2026-06-26 cleanup)
# ---------------------------------------------------------------------------

class TestKeyRotationChecks:
    """Tests for check_key_rotation_recent (FRED).

    Warning-only (never blocking). Passes with a warning when the date is
    unset, invalid or stale. The Alpaca twin (check_alpaca_key_rotation_recent)
    was removed with Alpaca on 2026-09-30.
    """

    def test_fred_rotation_unset_warns(self, tmp_path):
        """Unset FRED_KEY_ROTATED_DATE → warning-level PASS."""
        from scripts.preflight_check import check_key_rotation_recent
        s = _settings(tmp_path, FRED_KEY_ROTATED_DATE=None)
        with patch("scripts.preflight_check.settings", s):
            r = check_key_rotation_recent()
        assert r.passed
        assert r.warning
        assert r.name == "key_rotation_recent"
        assert r.reason  # non-empty message

    def test_fred_rotation_fresh_passes(self, tmp_path):
        """FRED key rotated 30 days ago → clean PASS (no warning)."""
        from scripts.preflight_check import check_key_rotation_recent
        fresh = (date.today() - timedelta(days=30)).isoformat()
        s = _settings(tmp_path, FRED_KEY_ROTATED_DATE=fresh)
        with patch("scripts.preflight_check.settings", s):
            r = check_key_rotation_recent()
        assert r.passed
        assert not r.warning
        assert "30" in r.reason

    def test_fred_rotation_stale_warns(self, tmp_path):
        """FRED key rotated 100 days ago → warning-level PASS (never blocking)."""
        from scripts.preflight_check import check_key_rotation_recent
        stale = (date.today() - timedelta(days=100)).isoformat()
        s = _settings(tmp_path, FRED_KEY_ROTATED_DATE=stale)
        with patch("scripts.preflight_check.settings", s):
            r = check_key_rotation_recent(max_age_days=90)
        assert r.passed  # warning-only — NEVER False
        assert r.warning
        assert "100" in r.reason

    def test_alpaca_rotation_check_is_gone(self):
        """Alpaca was removed 2026-09-30: no Alpaca rotation check remains in
        the module, the registry or the advisory auto-skip map."""
        import scripts.preflight_check as pf
        assert not hasattr(pf, "check_alpaca_key_rotation_recent")
        names = {fn.__name__ for fn in pf.ALL_CHECKS}
        assert "check_alpaca_key_rotation_recent" not in names
        assert "alpaca_key_rotation_recent" not in pf._ADVISORY_AUTO_SKIP


# ---------------------------------------------------------------------------
# advisory-mode auto-skip (Stage 2 — 2026-06-26 cleanup)
# ---------------------------------------------------------------------------

class TestAdvisoryModeAutoSkip:
    """ADVISORY_ONLY=True auto-skips heartbeat_fresh and validation_reports.

    These two checks would be false-positive failures in advisory mode:
    - ``heartbeat_fresh``: the heartbeat is written only by main_orchestrator.py;
      advisory runs via main.py do not require a persistent orchestrator process.
    - ``validation_reports``: validation reports gate live order submission;
      advisory mode produces signals only (no orders submitted to brokers).

    Both checks must revert to their real pass/fail logic when ADVISORY_ONLY=False.
    """

    def test_heartbeat_skipped_when_advisory_true(self, tmp_path):
        """heartbeat_fresh is auto-skipped (PASS) when ADVISORY_ONLY=True.

        tmp_path has no heartbeat.txt so the check would FAIL if it ran — the
        skip intercepts it before the file-access logic executes.
        """
        from scripts.preflight_check import run_checks
        s = _settings(tmp_path, ADVISORY_ONLY=True)
        with patch("scripts.preflight_check.settings", s):
            with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
                results = run_checks()
        hb = next(r for r in results if r.name == "heartbeat_fresh")
        assert hb.passed, f"Expected PASS (skipped), got FAIL: {hb.reason}"
        assert "skipped" in hb.reason.lower()
        assert "ADVISORY_ONLY" in hb.reason

    def test_validation_reports_skipped_when_advisory_true(self, tmp_path):
        """validation_reports is auto-skipped (PASS) when ADVISORY_ONLY=True.

        tmp_path has no reports/ dir so the check would FAIL if it ran.
        """
        from scripts.preflight_check import run_checks
        s = _settings(tmp_path, ADVISORY_ONLY=True)
        with patch("scripts.preflight_check.settings", s):
            with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
                results = run_checks()
        vr = next(r for r in results if r.name == "validation_reports")
        assert vr.passed, f"Expected PASS (skipped), got FAIL: {vr.reason}"
        assert "skipped" in vr.reason.lower()
        assert "ADVISORY_ONLY" in vr.reason

    def test_heartbeat_runs_real_logic_when_advisory_false(self, tmp_path):
        """heartbeat_fresh runs and FAILs when ADVISORY_ONLY=False and file is missing."""
        from scripts.preflight_check import run_checks
        s = _settings(tmp_path, ADVISORY_ONLY=False)
        with patch("scripts.preflight_check.settings", s):
            with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
                results = run_checks()
        hb = next(r for r in results if r.name == "heartbeat_fresh")
        assert not hb.passed, "Expected FAIL — no heartbeat.txt in tmp_path"
        assert "not found" in hb.reason

    def test_validation_reports_runs_real_logic_when_advisory_false(self, tmp_path):
        """validation_reports runs and FAILs when ADVISORY_ONLY=False and no reports exist."""
        from scripts.preflight_check import run_checks
        s = _settings(tmp_path, ADVISORY_ONLY=False)
        with patch("scripts.preflight_check.settings", s):
            with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
                results = run_checks()
        vr = next(r for r in results if r.name == "validation_reports")
        assert not vr.passed, "Expected FAIL — no reports/ dir in tmp_path"

    def test_skip_reasons_are_distinct_per_check(self, tmp_path):
        """Each auto-skipped check has a unique reason string (not a generic message)."""
        from scripts.preflight_check import _ADVISORY_AUTO_SKIP
        reasons = list(_ADVISORY_AUTO_SKIP.values())
        assert len(reasons) == len(set(reasons)), "Every auto-skip check must have a unique reason"
        # All six auto-skip entries must be present
        for name in (
            "paper_trading_mode", "dry_run_disabled", "paper_trading_duration",
            "heartbeat_fresh", "validation_reports", "no_unexpected_risk_blocks",
        ):
            assert name in _ADVISORY_AUTO_SKIP, f"{name} missing from _ADVISORY_AUTO_SKIP"

    def test_original_broker_checks_still_skipped(self, tmp_path):
        """All seven auto-skip checks are PASS under ADVISORY_ONLY=True."""
        from scripts.preflight_check import run_checks, _ADVISORY_AUTO_SKIP
        s = _settings(tmp_path, ADVISORY_ONLY=True)
        with patch("scripts.preflight_check.settings", s):
            with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
                results = run_checks()
        result_by_name = {r.name: r for r in results}
        for check_name in _ADVISORY_AUTO_SKIP:
            r = result_by_name.get(check_name)
            assert r is not None, f"{check_name} missing from run_checks output"
            assert r.passed, f"{check_name} should be skipped (PASS) under advisory mode"
            assert "skipped" in r.reason.lower(), f"{check_name} skip reason unclear: {r.reason}"


# ---------------------------------------------------------------------------
# Robinhood live-readiness checks (Tier 8 execution bridge)
# ---------------------------------------------------------------------------

class TestRobinhoodExecutionMode:
    """check_robinhood_execution_mode — mode validity + live-mode notional cap.

    Orthogonal to the pipeline's ADVISORY_ONLY quarantine: these checks are never
    auto-skipped.
    """

    def test_off_mode_passes_clean(self, tmp_path):
        """Default off mode → clean PASS, no warning."""
        from scripts.preflight_check import check_robinhood_execution_mode
        s = _settings(tmp_path, ROBINHOOD_EXECUTION_MODE="off")
        with patch("scripts.preflight_check.settings", s):
            r = check_robinhood_execution_mode()
        assert r.passed
        assert not r.warning
        assert r.name == "robinhood_execution_mode"
        assert r.reason

    def test_review_mode_passes_clean(self, tmp_path):
        """review mode → clean PASS, no warning (paper/dry-run)."""
        from scripts.preflight_check import check_robinhood_execution_mode
        s = _settings(tmp_path, ROBINHOOD_EXECUTION_MODE="review")
        with patch("scripts.preflight_check.settings", s):
            r = check_robinhood_execution_mode()
        assert r.passed
        assert not r.warning
        assert "review" in r.reason.lower()

    def test_live_without_cap_fails(self, tmp_path):
        """live mode with no notional cap → FAIL naming the cap setting."""
        from scripts.preflight_check import check_robinhood_execution_mode
        s = _settings(
            tmp_path,
            ROBINHOOD_EXECUTION_MODE="live",
            ROBINHOOD_MAX_NOTIONAL_PER_ORDER=0.0,
        )
        with patch("scripts.preflight_check.settings", s):
            r = check_robinhood_execution_mode()
        assert not r.passed
        assert "ROBINHOOD_MAX_NOTIONAL_PER_ORDER" in r.reason

    def test_live_with_cap_warns(self, tmp_path):
        """live mode with a positive cap → warning-level PASS."""
        from scripts.preflight_check import check_robinhood_execution_mode
        s = _settings(
            tmp_path,
            ROBINHOOD_EXECUTION_MODE="live",
            ROBINHOOD_MAX_NOTIONAL_PER_ORDER=500.0,
        )
        with patch("scripts.preflight_check.settings", s):
            r = check_robinhood_execution_mode()
        assert r.passed
        assert r.warning
        assert "live" in r.reason.lower()

    def test_invalid_mode_fails(self, tmp_path):
        """An unrecognized mode → FAIL (config typo must not degrade silently)."""
        from scripts.preflight_check import check_robinhood_execution_mode
        s = _settings(tmp_path, ROBINHOOD_EXECUTION_MODE="paper")
        with patch("scripts.preflight_check.settings", s):
            r = check_robinhood_execution_mode()
        assert not r.passed
        assert "invalid" in r.reason.lower()


class TestRobinhoodKillSwitchClear:
    """check_robinhood_kill_switch_clear — live mode requires an inactive kill switch."""

    def test_non_live_passes_without_checking_switch(self, tmp_path):
        """off/review mode → PASS regardless of kill-switch state."""
        from scripts.preflight_check import check_robinhood_kill_switch_clear
        # Even if a sentinel exists, non-live mode must pass.
        sentinel = tmp_path / "KILL_SWITCH"
        sentinel.write_text("x", encoding="utf-8")
        s = _settings(tmp_path, ROBINHOOD_EXECUTION_MODE="review")
        with patch("scripts.preflight_check.settings", s):
            with patch("execution.kill_switch.KILL_SWITCH_FILE", sentinel):
                r = check_robinhood_kill_switch_clear()
        assert r.passed
        assert r.name == "robinhood_kill_switch_clear"

    def test_live_with_active_switch_fails(self, tmp_path):
        """live mode with an active kill switch → FAIL mentioning the switch."""
        from scripts.preflight_check import check_robinhood_kill_switch_clear
        sentinel = tmp_path / "KILL_SWITCH"
        sentinel.write_text("halt", encoding="utf-8")
        s = _settings(
            tmp_path,
            ROBINHOOD_EXECUTION_MODE="live",
            ROBINHOOD_MAX_NOTIONAL_PER_ORDER=500.0,
        )
        with patch("scripts.preflight_check.settings", s):
            with patch("execution.kill_switch.KILL_SWITCH_FILE", sentinel):
                r = check_robinhood_kill_switch_clear()
        assert not r.passed
        assert "ACTIVE" in r.reason.upper()

    def test_live_with_inactive_switch_passes(self, tmp_path):
        """live mode with an inactive kill switch → PASS."""
        from scripts.preflight_check import check_robinhood_kill_switch_clear
        sentinel = tmp_path / "KILL_SWITCH"  # not written → inactive
        s = _settings(
            tmp_path,
            ROBINHOOD_EXECUTION_MODE="live",
            ROBINHOOD_MAX_NOTIONAL_PER_ORDER=500.0,
        )
        with patch("scripts.preflight_check.settings", s):
            with patch("execution.kill_switch.KILL_SWITCH_FILE", sentinel):
                r = check_robinhood_kill_switch_clear()
        assert r.passed
        assert r.reason


class TestRobinhoodQueueFresh:
    """check_robinhood_queue_fresh — live mode requires a fresh execution queue."""

    def test_non_live_passes_without_queue(self, tmp_path):
        """off/review mode → PASS even when no queue file exists."""
        from scripts.preflight_check import check_robinhood_queue_fresh
        s = _settings(tmp_path, ROBINHOOD_EXECUTION_MODE="off", OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_robinhood_queue_fresh()
        assert r.passed
        assert r.name == "robinhood_queue_fresh"

    def test_live_missing_queue_fails(self, tmp_path):
        """live mode with no execution_queue.json → FAIL with 'not found'."""
        from scripts.preflight_check import check_robinhood_queue_fresh
        s = _settings(
            tmp_path,
            ROBINHOOD_EXECUTION_MODE="live",
            ROBINHOOD_MAX_NOTIONAL_PER_ORDER=500.0,
            OUTPUT_DIR=tmp_path,
        )
        with patch("scripts.preflight_check.settings", s):
            r = check_robinhood_queue_fresh()
        assert not r.passed
        assert "not found" in r.reason

    def test_live_fresh_queue_passes(self, tmp_path):
        """live mode with a recently-generated queue → PASS."""
        from scripts.preflight_check import check_robinhood_queue_fresh
        queue = tmp_path / "execution_queue.json"
        queue.write_text(
            json.dumps({"generated_at": datetime.now(timezone.utc).isoformat()}),
            encoding="utf-8",
        )
        s = _settings(
            tmp_path,
            ROBINHOOD_EXECUTION_MODE="live",
            ROBINHOOD_MAX_NOTIONAL_PER_ORDER=500.0,
            OUTPUT_DIR=tmp_path,
        )
        with patch("scripts.preflight_check.settings", s):
            r = check_robinhood_queue_fresh(max_age_minutes=30.0)
        assert r.passed

    def test_live_stale_queue_fails(self, tmp_path):
        """live mode with a queue older than the limit → FAIL with age info."""
        from scripts.preflight_check import check_robinhood_queue_fresh
        queue = tmp_path / "execution_queue.json"
        stale_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat()
        queue.write_text(json.dumps({"generated_at": stale_ts}), encoding="utf-8")
        s = _settings(
            tmp_path,
            ROBINHOOD_EXECUTION_MODE="live",
            ROBINHOOD_MAX_NOTIONAL_PER_ORDER=500.0,
            OUTPUT_DIR=tmp_path,
        )
        with patch("scripts.preflight_check.settings", s):
            r = check_robinhood_queue_fresh(max_age_minutes=30.0)
        assert not r.passed
        assert "old" in r.reason.lower()

    @pytest.mark.parametrize("age_min,ok", [(45, True), (70, True), (80, False)])
    def test_default_limit_is_the_agentic_cycle_budget(self, tmp_path, age_min, ok):
        """With no explicit limit the check uses the cycle's shared budget
        (agentic_preflight.DEFAULT_STALE_AFTER_MINUTES, 75 min), so a queue the
        hourly daemon wrote 45 minutes ago is not reported stale."""
        from execution.agentic_preflight import DEFAULT_STALE_AFTER_MINUTES
        from scripts.preflight_check import check_robinhood_queue_fresh
        assert DEFAULT_STALE_AFTER_MINUTES == 75.0
        queue = tmp_path / "execution_queue.json"
        ts = (datetime.now(timezone.utc) - timedelta(minutes=age_min)).isoformat()
        queue.write_text(json.dumps({"generated_at": ts}), encoding="utf-8")
        s = _settings(
            tmp_path,
            ROBINHOOD_EXECUTION_MODE="live",
            ROBINHOOD_MAX_NOTIONAL_PER_ORDER=500.0,
            OUTPUT_DIR=tmp_path,
        )
        with patch("scripts.preflight_check.settings", s):
            r = check_robinhood_queue_fresh()
        assert r.passed is ok
        assert "75 min" in r.reason

    def test_live_queue_without_timestamp_fails(self, tmp_path):
        """live mode with a queue missing generated_at → FAIL (cannot verify)."""
        from scripts.preflight_check import check_robinhood_queue_fresh
        queue = tmp_path / "execution_queue.json"
        queue.write_text(json.dumps({"orders": []}), encoding="utf-8")
        s = _settings(
            tmp_path,
            ROBINHOOD_EXECUTION_MODE="live",
            ROBINHOOD_MAX_NOTIONAL_PER_ORDER=500.0,
            OUTPUT_DIR=tmp_path,
        )
        with patch("scripts.preflight_check.settings", s):
            r = check_robinhood_queue_fresh()
        assert not r.passed
        assert "generated_at" in r.reason


class TestRobinhoodSessionPresent:
    """check_robinhood_session_present — WARNING-only reminder about a
    cached Robinhood device-approval session. Unlike the retired TOTP-secret
    check this replaced, this check reads no `settings` field at all -- it
    inspects data.robinhood_session's cached-pickle helpers directly, so
    tests patch that module's _PICKLE_PATH rather than the
    scripts.preflight_check.settings singleton."""

    def test_missing_session_warns(self, tmp_path):
        """No cached session file → warning-level PASS (never blocking)."""
        import data.robinhood_session as robinhood_session
        from scripts.preflight_check import check_robinhood_session_present

        with patch.object(robinhood_session, "_PICKLE_PATH", tmp_path / "robinhood.pickle"):
            r = check_robinhood_session_present()
        assert r.passed  # warning-only — NEVER False
        assert r.warning
        assert r.name == "robinhood_session_present"

    def test_empty_session_file_warns(self, tmp_path):
        """A 0-byte session file → warning-level PASS."""
        import data.robinhood_session as robinhood_session
        from scripts.preflight_check import check_robinhood_session_present

        pickle_path = tmp_path / "robinhood.pickle"
        pickle_path.write_bytes(b"")
        with patch.object(robinhood_session, "_PICKLE_PATH", pickle_path):
            r = check_robinhood_session_present()
        assert r.passed
        assert r.warning

    def test_valid_session_passes_clean(self, tmp_path):
        """A loadable session pickle → clean PASS, no warning."""
        import pickle

        import data.robinhood_session as robinhood_session
        from scripts.preflight_check import check_robinhood_session_present

        pickle_path = tmp_path / "robinhood.pickle"
        with pickle_path.open("wb") as fh:
            pickle.dump(
                {"access_token": "tok", "device_token": "dev", "token_type": "Bearer"}, fh
            )
        with patch.object(robinhood_session, "_PICKLE_PATH", pickle_path):
            r = check_robinhood_session_present()
        assert r.passed
        assert not r.warning

    def test_check_error_degrades_to_warning_pass(self, monkeypatch):
        """An unexpected error while checking must never FAIL the gate --
        it degrades to a warning-level PASS, matching this check's own
        fail-safe (never-blocking) contract."""
        import data.robinhood_session as robinhood_session
        from scripts.preflight_check import check_robinhood_session_present

        def boom(*args, **kwargs):
            raise RuntimeError("simulated failure")

        monkeypatch.setattr(robinhood_session, "_is_loadable_session", boom)

        r = check_robinhood_session_present()
        assert r.passed
        assert r.warning


class TestRobinhoodChecksNotAutoSkipped:
    """All Robinhood checks are orthogonal to ADVISORY_ONLY — never auto-skipped."""

    def test_robinhood_checks_absent_from_advisory_auto_skip(self):
        from scripts.preflight_check import _ADVISORY_AUTO_SKIP
        for name in (
            "robinhood_execution_mode",
            "robinhood_kill_switch_clear",
            "robinhood_queue_fresh",
            "robinhood_session_present",
        ):
            assert name not in _ADVISORY_AUTO_SKIP

    def test_robinhood_checks_run_under_advisory_mode(self, tmp_path):
        """Under ADVISORY_ONLY=True the Robinhood checks still execute real logic."""
        from scripts.preflight_check import run_checks
        # live mode without a cap must still FAIL even in advisory mode.
        s = _settings(
            tmp_path,
            ADVISORY_ONLY=True,
            ROBINHOOD_EXECUTION_MODE="live",
            ROBINHOOD_MAX_NOTIONAL_PER_ORDER=0.0,
        )
        with patch("scripts.preflight_check.settings", s):
            with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
                results = run_checks()
        by_name = {r.name: r for r in results}
        assert not by_name["robinhood_execution_mode"].passed


# ---------------------------------------------------------------------------
# run_checks + --skip
# ---------------------------------------------------------------------------

class TestRunChecks:
    """``run_checks()`` collects one ``CheckResult`` per check in ``ALL_CHECKS``."""

    def test_skip_named_check(self, tmp_path):
        """Skipped checks appear in the result list as PASS with "(skipped)" reason.

        The result list always has ``len(ALL_CHECKS)`` entries regardless of
        the skip list so callers can zip it with ``ALL_CHECKS`` safely.
        """
        from scripts.preflight_check import run_checks
        s = _settings(tmp_path)
        with patch("scripts.preflight_check.settings", s):
            with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
                results = run_checks(skip=["paper_trading_duration", "heartbeat_fresh"])
        names = [r.name for r in results]
        assert "paper_trading_duration" in names
        assert "heartbeat_fresh" in names
        for r in results:
            if r.name in ("paper_trading_duration", "heartbeat_fresh"):
                assert r.passed
                assert "skipped" in r.reason.lower()

    def test_returns_result_for_every_check(self, tmp_path):
        """Skipping all checks still produces one result per check in ``ALL_CHECKS``."""
        from scripts.preflight_check import run_checks, ALL_CHECKS
        s = _settings(tmp_path)
        all_names = [fn.__name__.replace("check_", "") for fn in ALL_CHECKS]
        with patch("scripts.preflight_check.settings", s):
            with patch("scripts.preflight_check._REPO_ROOT", tmp_path):
                results = run_checks(skip=all_names)
        assert len(results) == len(ALL_CHECKS)


# ---------------------------------------------------------------------------
# main() exit code
# ---------------------------------------------------------------------------

class TestMainExitCode:
    """``main()`` returns 0 only when all checks pass; 1 if any fail."""

    def test_exits_0_when_all_pass(self, tmp_path):
        """Skipping all checks (all pass) → exit code 0.

        This verifies the plumbing from ``run_checks`` results to the return
        value without requiring a real environment.
        """
        from scripts.preflight_check import main, ALL_CHECKS
        skip_all = [fn.__name__.replace("check_", "") for fn in ALL_CHECKS]
        code = main(["--skip"] + skip_all)
        assert code == 0

    def test_exits_1_when_any_fail(self, tmp_path):
        """A single FAIL in the result set → exit code 1.

        We patch ``run_checks`` (not a specific ``check_*`` function) because
        ``ALL_CHECKS`` holds direct function references captured at import time;
        patching the attribute on the module after import does not affect the
        list.  Patching ``run_checks`` itself is the cleanest way to inject a
        known-failing result.
        """
        from scripts.preflight_check import main, CheckResult

        def _one_fail(skip=None, fire_alerts=False):
            return [CheckResult("fred_key_configured", False, "forced fail")]

        with patch("scripts.preflight_check.run_checks", _one_fail):
            code = main([])
        assert code == 1

    def test_json_output_format(self, tmp_path, capsys):
        """``--json`` flag → valid JSON array with required keys per entry.

        Machine consumers (e.g. a CI pipeline parsing the output) rely on
        the ``name``, ``passed``, and ``reason`` keys being present in every
        object in the array.
        """
        from scripts.preflight_check import main, ALL_CHECKS
        skip_all = [fn.__name__.replace("check_", "") for fn in ALL_CHECKS]
        main(["--json", "--skip"] + skip_all)
        out = capsys.readouterr().out
        data = json.loads(out)
        assert isinstance(data, list)
        assert all("name" in d and "passed" in d and "reason" in d for d in data)


# ---------------------------------------------------------------------------
# state_snapshot_fresh
# ---------------------------------------------------------------------------

class TestStateSnapshotFresh:
    """check_state_snapshot_fresh — cross-mode liveness indicator.

    Both main.py (advisory) and main_orchestrator.py write state_snapshot.json
    so this check is meaningful in both deployment modes.  It is NOT in
    _ADVISORY_AUTO_SKIP, unlike heartbeat_fresh.
    """

    def test_passes_when_snapshot_is_recent(self, tmp_path):
        """A snapshot with a current UTC timestamp passes within the age limit."""
        from scripts.preflight_check import check_state_snapshot_fresh
        snapshot = tmp_path / "state_snapshot.json"
        snapshot.write_text(
            json.dumps({"timestamp": datetime.now(timezone.utc).isoformat()}),
            encoding="utf-8",
        )
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_state_snapshot_fresh(max_age_hours=2.0)
        assert r.passed
        assert r.name == "state_snapshot_fresh"

    def test_fails_when_snapshot_is_stale(self, tmp_path):
        """A snapshot older than max_age_hours fails with age info in the reason."""
        from scripts.preflight_check import check_state_snapshot_fresh
        snapshot = tmp_path / "state_snapshot.json"
        stale_ts = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
        snapshot.write_text(
            json.dumps({"timestamp": stale_ts}),
            encoding="utf-8",
        )
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_state_snapshot_fresh(max_age_hours=2.0)
        assert not r.passed
        assert "old" in r.reason.lower()

    def test_fails_when_snapshot_is_missing(self, tmp_path):
        """No state_snapshot.json file → FAIL with 'not found' in reason."""
        from scripts.preflight_check import check_state_snapshot_fresh
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_state_snapshot_fresh()
        assert not r.passed
        assert "not found" in r.reason

    def test_falls_back_to_mtime_when_no_timestamp_field(self, tmp_path):
        """When 'timestamp' is absent, file mtime is used as fallback."""
        from scripts.preflight_check import check_state_snapshot_fresh
        import os, time
        snapshot = tmp_path / "state_snapshot.json"
        snapshot.write_text(json.dumps({"signals": []}), encoding="utf-8")
        # mtime is seconds-ago fresh, so this should pass
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_state_snapshot_fresh(max_age_hours=2.0)
        assert r.passed

    def test_not_in_advisory_auto_skip(self):
        """state_snapshot_fresh must NOT be auto-skipped in advisory mode —
        it is the advisory liveness check."""
        from scripts.preflight_check import _ADVISORY_AUTO_SKIP
        assert "state_snapshot_fresh" not in _ADVISORY_AUTO_SKIP

    def test_stale_but_paused_for_market_hours_is_warning_only_pass(self, tmp_path, monkeypatch):
        """A stale snapshot is expected (not a failure) when the automatic
        interval gate (ORCHESTRATOR_EXTENDED_HOURS_ONLY) is on and we're
        currently outside the 4am-8pm ET weekday window -- see main.py /
        desktop/daemon_runtime.py's automatic-trigger gate."""
        from scripts.preflight_check import check_state_snapshot_fresh
        snapshot = tmp_path / "state_snapshot.json"
        stale_ts = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
        snapshot.write_text(json.dumps({"timestamp": stale_ts}), encoding="utf-8")
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path, ORCHESTRATOR_EXTENDED_HOURS_ONLY=True)
        monkeypatch.setattr("shared.market_hours.is_extended_hours", lambda now: False)
        with patch("scripts.preflight_check.settings", s):
            r = check_state_snapshot_fresh(max_age_hours=2.0)
        assert r.passed
        assert r.warning
        assert "outside market hours" in r.reason.lower()

    def test_stale_and_gate_on_but_inside_window_still_fails(self, tmp_path, monkeypatch):
        """The gate being on doesn't excuse staleness DURING the window --
        only an out-of-window staleness is expected."""
        from scripts.preflight_check import check_state_snapshot_fresh
        snapshot = tmp_path / "state_snapshot.json"
        stale_ts = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
        snapshot.write_text(json.dumps({"timestamp": stale_ts}), encoding="utf-8")
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path, ORCHESTRATOR_EXTENDED_HOURS_ONLY=True)
        monkeypatch.setattr("shared.market_hours.is_extended_hours", lambda now: True)
        with patch("scripts.preflight_check.settings", s):
            r = check_state_snapshot_fresh(max_age_hours=2.0)
        assert not r.passed

    def test_stale_and_gate_off_still_fails_unconditionally(self, tmp_path, monkeypatch):
        """Pre-existing behavior: with the gate off, staleness always fails
        regardless of the hour."""
        from scripts.preflight_check import check_state_snapshot_fresh
        snapshot = tmp_path / "state_snapshot.json"
        stale_ts = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
        snapshot.write_text(json.dumps({"timestamp": stale_ts}), encoding="utf-8")
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path, ORCHESTRATOR_EXTENDED_HOURS_ONLY=False)
        monkeypatch.setattr("shared.market_hours.is_extended_hours", lambda now: False)
        with patch("scripts.preflight_check.settings", s):
            r = check_state_snapshot_fresh(max_age_hours=2.0)
        assert not r.passed

    def test_paused_check_failure_degrades_to_blocking_failure(self, tmp_path, monkeypatch):
        """Dead-letter by design (CONSTRAINT #6): a broken market-hours check
        must never turn a real staleness failure into a false pass."""
        from scripts.preflight_check import check_state_snapshot_fresh
        snapshot = tmp_path / "state_snapshot.json"
        stale_ts = (datetime.now(timezone.utc) - timedelta(hours=6)).isoformat()
        snapshot.write_text(json.dumps({"timestamp": stale_ts}), encoding="utf-8")
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path, ORCHESTRATOR_EXTENDED_HOURS_ONLY=True)

        def _raise(now):
            raise RuntimeError("boom")

        monkeypatch.setattr("shared.market_hours.is_extended_hours", _raise)
        with patch("scripts.preflight_check.settings", s):
            r = check_state_snapshot_fresh(max_age_hours=2.0)
        assert not r.passed


# ---------------------------------------------------------------------------
# _ADVISORY_AUTO_SKIP expanded set
# ---------------------------------------------------------------------------

class TestAdvisoryAutoSkip:
    """Verify that all 6 expected checks are in _ADVISORY_AUTO_SKIP.

    Three broker-dependent checks (paper_trading_mode, dry_run_disabled,
    paper_trading_duration) plus three advisory false-positive checks added in
    Stage 2. The Alpaca credential and key-rotation checks were removed with
    Alpaca on 2026-09-30.
    """

    def test_original_broker_checks_present(self):
        """The broker-dependent checks are still auto-skipped."""
        from scripts.preflight_check import _ADVISORY_AUTO_SKIP
        broker_checks = {
            "paper_trading_mode",
            "dry_run_disabled",
            "paper_trading_duration",
        }
        assert broker_checks.issubset(set(_ADVISORY_AUTO_SKIP))

    def test_heartbeat_fresh_in_auto_skip(self):
        """heartbeat_fresh is auto-skipped because main.py (advisory) does not write it."""
        from scripts.preflight_check import _ADVISORY_AUTO_SKIP
        assert "heartbeat_fresh" in _ADVISORY_AUTO_SKIP

    def test_validation_reports_in_auto_skip(self):
        """validation_reports gates live deployment, not advisory operation."""
        from scripts.preflight_check import _ADVISORY_AUTO_SKIP
        assert "validation_reports" in _ADVISORY_AUTO_SKIP

    def test_no_unexpected_risk_blocks_in_auto_skip(self):
        """no_unexpected_risk_blocks is irrelevant in advisory mode (no orders)."""
        from scripts.preflight_check import _ADVISORY_AUTO_SKIP
        assert "no_unexpected_risk_blocks" in _ADVISORY_AUTO_SKIP

    def test_auto_skip_has_seven_entries(self):
        """Exactly 7 checks are in _ADVISORY_AUTO_SKIP (3 broker + 3 false-positives
        + the warning-only validation_reports_research line, 2026-11-21)."""
        from scripts.preflight_check import _ADVISORY_AUTO_SKIP
        assert len(_ADVISORY_AUTO_SKIP) == 7

    def test_state_snapshot_not_auto_skipped(self):
        """state_snapshot_fresh must remain active in advisory mode (it IS the liveness check)."""
        from scripts.preflight_check import _ADVISORY_AUTO_SKIP
        assert "state_snapshot_fresh" not in _ADVISORY_AUTO_SKIP

    def test_advisory_auto_skip_applied_by_run_checks(self, tmp_path):
        """run_checks marks all _ADVISORY_AUTO_SKIP checks as PASS when ADVISORY_ONLY=True."""
        from scripts.preflight_check import run_checks, _ADVISORY_AUTO_SKIP
        s = _settings(tmp_path)
        s.ADVISORY_ONLY = True
        with patch("scripts.preflight_check.settings", s):
            results = run_checks(skip=[
                "fred_key_configured",
                "key_rotation_recent",
                "advisory_only_active",
                "macro_regime_gate_enabled",
                "env_not_committed",
                "kill_switch_inactive",
                "state_snapshot_fresh",
                "db_exists",
            ])
        by_name = {r.name: r for r in results}
        for name in _ADVISORY_AUTO_SKIP:
            assert by_name[name].passed, f"Expected {name} to be auto-skipped (PASS)"
            assert "ADVISORY_ONLY" in by_name[name].reason


# ---------------------------------------------------------------------------
# calibration_drift
# ---------------------------------------------------------------------------

class TestCalibrationDrift:
    """check_calibration_drift() takes a fast path that avoids importing
    ``evaluation_engine`` (which pulls in pandas transitively — the single
    largest import cost in this script) whenever the decision log doesn't
    exist yet, since ``recommendation_tracking_report()`` would immediately
    hit the same empty-rows branch anyway. The fast path must report the
    exact same PASS/warning verdict and reason text as the real function's
    own empty-rows branch — this is a performance change, not a behavior
    change.
    """

    def test_fast_path_skips_heavy_import_when_log_missing(self, monkeypatch, tmp_path):
        from scripts.preflight_check import check_calibration_drift

        monkeypatch.setattr("scripts.preflight_check.settings", _settings(tmp_path))  # no decision log here
        # Poison the import: if a future edit removes the fast path and this
        # check falls through to `from evaluation_engine import ...`, that
        # import now raises instead of silently succeeding — turning a
        # perf regression into a visible test failure via the assertions
        # below, rather than this test staying green while quietly paying
        # the pandas import cost again.
        monkeypatch.setitem(sys.modules, "evaluation_engine", None)

        r = check_calibration_drift()

        assert r.passed is True
        assert r.warning is True
        assert "Insufficient history" in r.reason
        assert "could not run" not in r.reason  # would indicate the except-clause fallback fired

    def test_real_path_still_used_when_log_file_present_but_empty(self, monkeypatch, tmp_path):
        """When the log file DOES exist (even empty), the real
        ``recommendation_tracking_report()`` machinery must still run
        normally — the fast path must never trigger on a false positive."""
        from scripts.preflight_check import check_calibration_drift

        monkeypatch.setattr("scripts.preflight_check.settings", _settings(tmp_path))
        (tmp_path / "decision_log.jsonl").write_text("")

        r = check_calibration_drift()

        assert r.passed is True
        assert r.warning is True
        assert "Insufficient history" in r.reason

    @staticmethod
    def _run(monkeypatch, tmp_path, returns, *, open_trades=False):
        """The whole check over a decision log in OUTPUT_DIR with one acted BUY
        per value in ``returns`` (the trade's real result) and flat model prices."""
        import pandas as pd

        from scripts.preflight_check import check_calibration_drift

        monkeypatch.setattr("scripts.preflight_check.settings", _settings(tmp_path))
        days = pd.bdate_range("2025-01-02", periods=len(returns))
        (tmp_path / "decision_log.jsonl").write_text("".join(json.dumps({
            "symbol": "AAPL", "action_taken": "acted", "signal_action": "BUY", "conviction": 0.5,
            "notes": "", "timestamp": f"{d.date()}T15:00:00Z", "signal_ts": f"{d.date()}T15:00:00Z",
            "trade_id": i}) + "\n" for i, d in enumerate(days)))
        trades = pd.DataFrame({
            "trade_id": range(len(returns)), "side": "long", "entry_price": 100.0,
            "exit_price": [None if open_trades else 100.0 * (1 + r) for r in returns],
            "entry_ts": None, "exit_ts": None})
        bars = pd.DataFrame({"Close": 100.0}, index=pd.bdate_range("2024-12-02", "2026-02-27"))

        class _Trades:
            def __init__(self, *, readonly):
                assert readonly is True

            def get_trade_history(self, symbol):
                return trades

        class _Bars:
            def get_bars_bulk(self, symbols, lookback_days):
                return {s: bars for s in symbols}

        alerts = []
        monkeypatch.setattr("transactions_store.TransactionsStore", _Trades)
        monkeypatch.setattr("data.historical_store.HistoricalStore", _Bars)
        monkeypatch.setattr("observability.alerts.send_alert", lambda *a, **k: alerts.append(a))
        return check_calibration_drift(), alerts

    def test_warns_on_a_real_shift_in_results(self, monkeypatch, tmp_path):
        """Results fell from +10% to -20% halfway through 60 trades. The check
        used to pass no trade store, see no result and report no drift."""
        r, alerts = self._run(monkeypatch, tmp_path, [0.10] * 30 + [-0.20] * 30)
        assert r.passed is True and r.warning is True
        assert "drift detected" in r.reason
        assert len(alerts) == 1

    def test_steady_results_are_a_clean_pass(self, monkeypatch, tmp_path):
        r, alerts = self._run(monkeypatch, tmp_path, [0.02, -0.01] * 30)
        assert r.passed is True and not r.warning
        assert "across 60 signal(s) with a result" in r.reason and alerts == []

    @pytest.mark.parametrize("returns, open_trades, n", [
        ([0.10] * 10 + [-0.20] * 10, False, 20),  # too short for the threshold to be reachable
        ([0.10] * 60, True, 0),                    # open trades have no result yet
    ])
    def test_too_few_results_is_never_reported_as_no_drift(self, monkeypatch, tmp_path, returns, open_trades, n):
        r, alerts = self._run(monkeypatch, tmp_path, returns, open_trades=open_trades)
        assert r.passed is True and r.warning is True
        assert f"{n} of {len(returns)} tracked" in r.reason and "No calibration drift" not in r.reason
        assert alerts == []

    def test_included_in_all_checks(self):
        from scripts.preflight_check import ALL_CHECKS, check_calibration_drift
        assert check_calibration_drift in ALL_CHECKS


# ---------------------------------------------------------------------------
# alert_channels_reachable (Phase O4)
# ---------------------------------------------------------------------------

class TestAlertChannelsReachable:
    """check_alert_channels_reachable() is warning-only (never blocks the
    overall gate) regardless of whether channels are healthy, broken, or the
    health-check machinery itself raises.
    """

    def test_all_healthy_is_warning_only_pass(self):
        from scripts.preflight_check import check_alert_channels_reachable
        fake_health = lambda: {"console": {"ok": True, "error": None}}
        with patch("observability.alerts.check_channel_health", fake_health):
            r = check_alert_channels_reachable()
        assert r.passed
        assert r.warning is True

    def test_broken_channel_still_passes_but_warns(self):
        """A genuinely broken channel must not fail the overall preflight gate —
        only surface as a warning so the operator can fix it before relying on it."""
        from scripts.preflight_check import check_alert_channels_reachable
        fake_health = lambda: {
            "console": {"ok": True, "error": None},
            "discord": {"ok": False, "error": "connection refused"},
        }
        with patch("observability.alerts.check_channel_health", fake_health):
            r = check_alert_channels_reachable()
        assert r.passed  # never blocking
        assert r.warning is True
        assert "discord" in r.reason
        assert "connection refused" in r.reason

    def test_no_channels_configured_passes(self):
        from scripts.preflight_check import check_alert_channels_reachable
        fake_health = lambda: {}
        with patch("observability.alerts.check_channel_health", fake_health):
            r = check_alert_channels_reachable()
        assert r.passed
        assert r.warning is True

    def test_health_check_raising_degrades_to_warning_pass_never_fail(self):
        """A broken health-check itself must not become a new failure mode for go-live."""
        from scripts.preflight_check import check_alert_channels_reachable

        def raising_health():
            raise RuntimeError("observability module broken")

        with patch("observability.alerts.check_channel_health", raising_health):
            r = check_alert_channels_reachable()  # must not raise
        assert r.passed
        assert r.warning is True

    def test_included_in_all_checks(self):
        from scripts.preflight_check import ALL_CHECKS, check_alert_channels_reachable
        assert check_alert_channels_reachable in ALL_CHECKS

    def test_run_checks_never_fails_gate_on_broken_channel(self):
        """End-to-end: a broken alert channel surfaces in run_checks() results
        as warning=True and does not, by itself, cause main()'s exit code to
        be 1 (warnings don't count toward the fail total).

        ALL_CHECKS is patched to just this one check so the test is isolated
        from every other check's environment requirements.
        """
        from scripts.preflight_check import run_checks, check_alert_channels_reachable
        fake_health = lambda: {"discord": {"ok": False, "error": "timeout"}}
        with patch("scripts.preflight_check.ALL_CHECKS", [check_alert_channels_reachable]):
            with patch("observability.alerts.check_channel_health", fake_health):
                results = run_checks(skip=[])
        assert len(results) == 1
        assert results[0].name == "alert_channels_reachable"
        assert results[0].passed
        assert results[0].warning
        assert all(r.passed for r in results)  # exit-code-relevant condition

# ---------------------------------------------------------------------------
# prompt_registry_signing_key_configured
# ---------------------------------------------------------------------------

class TestPromptRegistrySigningKeyConfigured:
    """A remote-fetching Prompt Registry backend (http/firestore) with no
    signing key would skip signature verification entirely — blocking, not
    warning-only, since the risk (unverified content reaching every live LLM
    call site) is independent of trading mode. See
    docs/known_issues/prompt_registry_unsigned_remote_adoption.md.
    """

    def test_passes_when_disabled(self, tmp_path):
        from scripts.preflight_check import check_prompt_registry_signing_key_configured
        s = _settings(tmp_path, PROMPT_REGISTRY_ENABLED=False)
        with patch("scripts.preflight_check.settings", s):
            r = check_prompt_registry_signing_key_configured()
        assert r.passed
        assert not r.warning

    def test_fails_when_http_backend_enabled_without_signing_key(self, tmp_path):
        from scripts.preflight_check import check_prompt_registry_signing_key_configured
        s = _settings(
            tmp_path,
            PROMPT_REGISTRY_ENABLED=True,
            PROMPT_REGISTRY_BACKEND="http",
            PROMPT_REGISTRY_SIGNING_KEY=None,
        )
        with patch("scripts.preflight_check.settings", s):
            r = check_prompt_registry_signing_key_configured()
        assert not r.passed
        assert not r.warning  # blocking, not a warning
        assert "PROMPT_REGISTRY_SIGNING_KEY" in r.reason

    def test_fails_when_firestore_backend_enabled_without_signing_key(self, tmp_path):
        from scripts.preflight_check import check_prompt_registry_signing_key_configured
        s = _settings(
            tmp_path,
            PROMPT_REGISTRY_ENABLED=True,
            PROMPT_REGISTRY_BACKEND="firestore",
            PROMPT_REGISTRY_SIGNING_KEY=None,
        )
        with patch("scripts.preflight_check.settings", s):
            r = check_prompt_registry_signing_key_configured()
        assert not r.passed
        assert not r.warning

    def test_passes_when_local_backend_without_signing_key(self, tmp_path):
        """LocalJSONStore never fetches over the network — no signing required."""
        from scripts.preflight_check import check_prompt_registry_signing_key_configured
        s = _settings(
            tmp_path,
            PROMPT_REGISTRY_ENABLED=True,
            PROMPT_REGISTRY_BACKEND="local",
            PROMPT_REGISTRY_SIGNING_KEY=None,
        )
        with patch("scripts.preflight_check.settings", s):
            r = check_prompt_registry_signing_key_configured()
        assert r.passed

    def test_passes_when_http_backend_has_signing_key(self, tmp_path):
        from scripts.preflight_check import check_prompt_registry_signing_key_configured
        s = _settings(
            tmp_path,
            PROMPT_REGISTRY_ENABLED=True,
            PROMPT_REGISTRY_BACKEND="http",
            PROMPT_REGISTRY_SIGNING_KEY="a-real-shared-secret",
        )
        with patch("scripts.preflight_check.settings", s):
            r = check_prompt_registry_signing_key_configured()
        assert r.passed
        assert not r.warning

    def test_included_in_all_checks(self):
        from scripts.preflight_check import ALL_CHECKS, check_prompt_registry_signing_key_configured
        assert check_prompt_registry_signing_key_configured in ALL_CHECKS


# ---------------------------------------------------------------------------
# live_order_routing (replaces broker_backend_matches_live_intent, 2026-09-30)
# ---------------------------------------------------------------------------

class TestLiveOrderRouting:
    """Going live is not blocked -- it means the automated pipeline places NO
    orders (no live pipeline broker since Alpaca was removed) -- but it must
    be loud: a warning-level PASS naming the Robinhood queue."""

    def test_going_live_passes_with_warning(self, tmp_path):
        from scripts.preflight_check import check_live_order_routing
        s = _settings(tmp_path, ADVISORY_ONLY=False, PAPER_TRADING=False)
        with patch("settings.settings", s):
            r = check_live_order_routing()
        assert r.name == "live_order_routing"
        assert r.passed
        assert r.warning
        assert "NO orders" in r.reason
        assert "Robinhood" in r.reason

    def test_paper_passes_clean(self, tmp_path):
        from scripts.preflight_check import check_live_order_routing
        s = _settings(tmp_path, ADVISORY_ONLY=False, PAPER_TRADING=True)
        with patch("settings.settings", s), patch("scripts.preflight_check.settings", s):
            r = check_live_order_routing()
        assert r.passed
        assert not r.warning
        assert "paper ledger" in r.reason

    def test_advisory_passes_clean_even_with_paper_off(self, tmp_path):
        """ADVISORY_ONLY=True is never 'going live', whatever PAPER_TRADING says."""
        from scripts.preflight_check import check_live_order_routing
        s = _settings(tmp_path, ADVISORY_ONLY=True, PAPER_TRADING=False)
        with patch("settings.settings", s), patch("scripts.preflight_check.settings", s):
            r = check_live_order_routing()
        assert r.passed
        assert not r.warning

    def test_registered_and_never_auto_skipped(self):
        import scripts.preflight_check as pf
        assert pf.check_live_order_routing in pf.ALL_CHECKS
        assert "live_order_routing" not in pf._ADVISORY_AUTO_SKIP
        assert not hasattr(pf, "check_broker_backend_matches_live_intent")
        assert not hasattr(pf, "check_alpaca_configured")


# ---------------------------------------------------------------------------
# no_stray_database_files
# ---------------------------------------------------------------------------

class TestNoStrayDatabaseFiles:
    """check_no_stray_database_files() is a WARNING-ONLY diagnostic tripwire
    for the 2026-08 forecast_tracker.py incident: a hardcoded CWD-relative DB
    default bypassed db_config.resolve_database_url() and silently wrote
    millions of rows to a stale, non-canonical quant_platform.db at the repo
    root for hours after the daemon restarted onto LOCAL_DATA_ROOT-aware code.

    Every test fully isolates ``_REPO_ROOT`` (patched to a private ``tmp_path``
    subdirectory) and ``db_config.resolve_database_url`` (patched directly,
    since the check imports it lazily inside the function body) so nothing
    here ever touches the real repo root, real settings.LOCAL_DATA_ROOT, or
    any real file on the host machine.
    """

    def _repo_and_canonical(self, tmp_path: Path) -> tuple[Path, Path]:
        """Build two disjoint directories: a fake repo root and a fake
        canonical (LOCAL_DATA_ROOT-style) DB directory, so a stray file
        written at the repo root is unambiguously distinct from the
        canonical file."""
        repo_root = tmp_path / "repo"
        canonical_dir = tmp_path / "local_data_root"
        repo_root.mkdir()
        canonical_dir.mkdir()
        return repo_root, canonical_dir

    def test_canonical_only_no_stray_passes_cleanly(self, tmp_path):
        """(a) Only the canonical DB exists -- no stray file anywhere in the
        bounded search scope -- must PASS with no warning noise."""
        from scripts.preflight_check import check_no_stray_database_files

        repo_root, canonical_dir = self._repo_and_canonical(tmp_path)
        canonical_db = canonical_dir / "quant_platform.db"
        canonical_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)

        with patch("scripts.preflight_check._REPO_ROOT", repo_root), \
             patch("db_config.resolve_database_url", return_value=f"sqlite:///{canonical_db}"):
            r = check_no_stray_database_files()

        assert r.passed
        assert not r.warning
        assert r.name == "no_stray_database_files"
        assert "No stray" in r.reason

    def test_stray_file_present_but_stale_passes_cleanly(self, tmp_path):
        """(b) A stray file exists at the repo root but hasn't been touched
        in a long time (48h ago, past the 24h default threshold) -- a
        genuinely stale leftover, not an active split-brain write target --
        must PASS with no false alarm."""
        from scripts.preflight_check import check_no_stray_database_files
        import os
        import time

        repo_root, canonical_dir = self._repo_and_canonical(tmp_path)
        canonical_db = canonical_dir / "quant_platform.db"
        canonical_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)

        stray_db = repo_root / "quant_platform.db"
        stray_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)
        old_time = time.time() - (48 * 3600)  # 48h ago -- past the 24h default window
        os.utime(stray_db, (old_time, old_time))

        with patch("scripts.preflight_check._REPO_ROOT", repo_root), \
             patch("db_config.resolve_database_url", return_value=f"sqlite:///{canonical_db}"):
            r = check_no_stray_database_files(max_age_hours=24.0)

        assert r.passed
        assert not r.warning
        assert "stale leftover" in r.reason

    def test_stray_file_recently_modified_warns_with_specifics(self, tmp_path):
        """(c) A stray file exists at the repo root AND was just modified --
        something is actively writing to the wrong location -- must produce a
        WARNING (never a blocking FAIL) that names both the exact stray path
        and the canonical path it should be at instead."""
        from scripts.preflight_check import check_no_stray_database_files

        repo_root, canonical_dir = self._repo_and_canonical(tmp_path)
        canonical_db = canonical_dir / "quant_platform.db"
        canonical_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)

        stray_db = repo_root / "quant_platform.db"
        stray_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)  # fresh mtime (just written)

        with patch("scripts.preflight_check._REPO_ROOT", repo_root), \
             patch("db_config.resolve_database_url", return_value=f"sqlite:///{canonical_db}"):
            r = check_no_stray_database_files(max_age_hours=24.0)

        assert r.passed  # WARNING, never a blocking FAIL
        assert r.warning is True
        assert str(stray_db) in r.reason
        assert str(canonical_db.resolve()) in r.reason
        assert "ACTIVELY WRITING" in r.reason

    def test_non_sqlite_database_url_skips_gracefully(self, tmp_path):
        """(d) A Postgres (or any non-sqlite) DATABASE_URL makes this check a
        no-op -- it only makes sense for the sqlite-default deployment shape
        -- and it must never raise."""
        from scripts.preflight_check import check_no_stray_database_files

        repo_root, _canonical_dir = self._repo_and_canonical(tmp_path)

        with patch("scripts.preflight_check._REPO_ROOT", repo_root), \
             patch(
                 "db_config.resolve_database_url",
                 return_value="postgresql://user:pass@host:5432/investyo",
             ):
            r = check_no_stray_database_files()  # must not raise

        assert r.passed
        assert not r.warning
        assert "not sqlite" in r.reason.lower()

    def test_resolve_database_url_raising_degrades_to_warning_pass_never_fail(self, tmp_path):
        """A broken resolver itself must not become a new failure mode for
        the go-live gate -- mirrors this module's other diagnostic checks
        (e.g. check_alert_channels_reachable)."""
        from scripts.preflight_check import check_no_stray_database_files

        repo_root, _canonical_dir = self._repo_and_canonical(tmp_path)

        def raising_resolver():
            raise RuntimeError("db_config broken")

        with patch("scripts.preflight_check._REPO_ROOT", repo_root), \
             patch("db_config.resolve_database_url", raising_resolver):
            r = check_no_stray_database_files()  # must not raise

        assert r.passed
        assert r.warning is True

    def test_same_physical_file_is_not_flagged_as_stray(self, tmp_path):
        """When the canonical DB itself happens to live at the repo root
        (e.g. LOCAL_DATA_ROOT coincides with the repo root), that file must
        NOT be flagged as its own stray copy."""
        from scripts.preflight_check import check_no_stray_database_files

        repo_root = tmp_path / "repo"
        repo_root.mkdir()
        canonical_db = repo_root / "quant_platform.db"
        canonical_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)

        with patch("scripts.preflight_check._REPO_ROOT", repo_root), \
             patch("db_config.resolve_database_url", return_value=f"sqlite:///{canonical_db}"):
            r = check_no_stray_database_files()

        assert r.passed
        assert not r.warning
        assert "No stray" in r.reason

    def test_included_in_all_checks(self):
        from scripts.preflight_check import ALL_CHECKS, check_no_stray_database_files
        assert check_no_stray_database_files in ALL_CHECKS

    def test_run_checks_never_fails_gate_on_recent_stray(self, tmp_path):
        """End-to-end: a recently-modified stray DB file surfaces in
        run_checks() results as warning=True and does not, by itself, cause
        main()'s exit code to be 1 (warnings don't count toward the fail
        total). ALL_CHECKS is patched to just this one check so the test is
        isolated from every other check's environment requirements.
        """
        from scripts.preflight_check import run_checks, check_no_stray_database_files

        repo_root, canonical_dir = self._repo_and_canonical(tmp_path)
        canonical_db = canonical_dir / "quant_platform.db"
        canonical_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)
        stray_db = repo_root / "quant_platform.db"
        stray_db.write_bytes(b"SQLite format 3\x00" + b"\x00" * 100)

        with patch("scripts.preflight_check.ALL_CHECKS", [check_no_stray_database_files]), \
             patch("scripts.preflight_check._REPO_ROOT", repo_root), \
             patch("db_config.resolve_database_url", return_value=f"sqlite:///{canonical_db}"):
            results = run_checks(skip=[])

        assert len(results) == 1
        assert results[0].name == "no_stray_database_files"
        assert results[0].passed
        assert results[0].warning
        assert all(r.passed for r in results)  # exit-code-relevant condition


# ---------------------------------------------------------------------------
# output_dir_matches_local_data_root
# ---------------------------------------------------------------------------

class TestOutputDirMatchesLocalDataRoot:
    """check_output_dir_matches_local_data_root() is a WARNING-ONLY diagnostic
    tripwire for the OUTPUT_DIR-migration incident: a stale/legacy
    ``OUTPUT_DIR=./output`` line in ``.env`` (predating settings.LOCAL_DATA_ROOT
    entirely) silently and completely defeated the OUTPUT_DIR half of the
    LOCAL_DATA_ROOT migration -- state_snapshot.json, daemon.json, heartbeat.txt,
    decision_log.jsonl, and execution_queue.json kept writing to the old
    repo-relative path while everything anchored directly to LOCAL_DATA_ROOT
    (the DB, models, caches, logs) correctly moved.

    Every test uses ``patch("scripts.preflight_check.settings", s)`` (this
    module's shared convention, since the check reads ``settings.OUTPUT_DIR``/
    ``settings.LOCAL_DATA_ROOT`` at call time) with both fields pointed at
    private ``tmp_path`` subdirectories, so nothing here ever touches the real
    machine's actual settings or its real ``~/.stockpy_local``.
    """

    def test_output_dir_derived_from_local_data_root_passes_cleanly(self, tmp_path):
        """(a) OUTPUT_DIR unset/derived -- i.e. it already equals
        LOCAL_DATA_ROOT / "output", exactly what the model_validator would
        have produced with no override -- must PASS with no warning noise."""
        from scripts.preflight_check import check_output_dir_matches_local_data_root

        local_data_root = tmp_path / "stockpy_local"
        local_data_root.mkdir()
        output_dir = local_data_root / "output"
        output_dir.mkdir()

        s = _settings(tmp_path, OUTPUT_DIR=output_dir, LOCAL_DATA_ROOT=local_data_root)
        with patch("scripts.preflight_check.settings", s):
            r = check_output_dir_matches_local_data_root()

        assert r.passed
        assert not r.warning
        assert r.name == "output_dir_matches_local_data_root"
        assert "matches the LOCAL_DATA_ROOT-derived default" in r.reason

    def test_explicit_override_to_different_path_warns_with_both_paths_named(self, tmp_path):
        """(b) OUTPUT_DIR explicitly overridden to a DIFFERENT directory (the
        real incident's exact shape: a stale ./output left over from before
        LOCAL_DATA_ROOT existed) must produce a WARNING (never a blocking
        FAIL) naming both the actual OUTPUT_DIR and the LOCAL_DATA_ROOT-derived
        path it would otherwise be, plus the actionable fix."""
        from scripts.preflight_check import check_output_dir_matches_local_data_root

        local_data_root = tmp_path / "stockpy_local"
        local_data_root.mkdir()
        stale_output_dir = tmp_path / "legacy_repo_output"
        stale_output_dir.mkdir()

        s = _settings(tmp_path, OUTPUT_DIR=stale_output_dir, LOCAL_DATA_ROOT=local_data_root)
        with patch("scripts.preflight_check.settings", s):
            r = check_output_dir_matches_local_data_root()

        assert r.passed  # WARNING, never a blocking FAIL
        assert r.warning is True
        assert str(stale_output_dir.resolve()) in r.reason
        assert str((local_data_root / "output").resolve()) in r.reason
        assert "OUTPUT_DIR=" in r.reason
        assert "LOCAL_DATA_ROOT" in r.reason
        assert "state_snapshot.json" in r.reason
        assert "daemon.json" in r.reason
        assert "heartbeat.txt" in r.reason
        assert "decision_log.jsonl" in r.reason
        assert "execution_queue.json" in r.reason

    def test_override_coincidentally_matching_derived_path_passes_cleanly(self, tmp_path):
        """(c) An OUTPUT_DIR override that happens to coincidentally resolve
        to the exact same path LOCAL_DATA_ROOT / "output" would derive --
        e.g. via a non-normalized string containing a redundant ".." segment
        -- must PASS with no false alarm."""
        from scripts.preflight_check import check_output_dir_matches_local_data_root

        local_data_root = tmp_path / "stockpy_local"
        local_data_root.mkdir()
        output_dir = local_data_root / "output"
        output_dir.mkdir()
        # A differently-spelled but equivalent path once resolved: goes down
        # into a sibling dir and back up into "output".
        coincidental_override = local_data_root / "output" / ".." / "output"

        s = _settings(
            tmp_path, OUTPUT_DIR=coincidental_override, LOCAL_DATA_ROOT=local_data_root
        )
        with patch("scripts.preflight_check.settings", s):
            r = check_output_dir_matches_local_data_root()

        assert r.passed
        assert not r.warning
        assert "matches the LOCAL_DATA_ROOT-derived default" in r.reason

    def test_missing_output_dir_degrades_to_clean_pass_never_raises(self, tmp_path):
        """A None OUTPUT_DIR (should not occur in production once the
        model_validator has run, but this check must never assume that)
        degrades to a clean, non-crashing PASS."""
        from scripts.preflight_check import check_output_dir_matches_local_data_root

        s = _settings(tmp_path, OUTPUT_DIR=None, LOCAL_DATA_ROOT=tmp_path / "stockpy_local")
        with patch("scripts.preflight_check.settings", s):
            r = check_output_dir_matches_local_data_root()  # must not raise

        assert r.passed
        assert not r.warning

    def test_settings_attribute_access_raising_degrades_to_warning_pass_never_fail(self, tmp_path):
        """A broken settings object itself must not become a new failure mode
        for the go-live gate -- mirrors check_no_stray_database_files's own
        raising-resolver test."""
        from scripts.preflight_check import check_output_dir_matches_local_data_root

        class _BrokenSettings:
            @property
            def OUTPUT_DIR(self):
                raise RuntimeError("settings broken")

            LOCAL_DATA_ROOT = None

        with patch("scripts.preflight_check.settings", _BrokenSettings()):
            r = check_output_dir_matches_local_data_root()  # must not raise

        assert r.passed
        assert r.warning is True

    def test_included_in_all_checks(self):
        from scripts.preflight_check import ALL_CHECKS, check_output_dir_matches_local_data_root
        assert check_output_dir_matches_local_data_root in ALL_CHECKS

    def test_run_checks_never_fails_gate_on_output_dir_mismatch(self, tmp_path):
        """End-to-end: a mismatched OUTPUT_DIR surfaces in run_checks() results
        as warning=True and does not, by itself, cause main()'s exit code to
        be 1 (warnings don't count toward the fail total). ALL_CHECKS is
        patched to just this one check so the test is isolated from every
        other check's environment requirements.
        """
        from scripts.preflight_check import (
            run_checks,
            check_output_dir_matches_local_data_root,
        )

        local_data_root = tmp_path / "stockpy_local"
        local_data_root.mkdir()
        stale_output_dir = tmp_path / "legacy_repo_output"
        stale_output_dir.mkdir()

        s = _settings(tmp_path, OUTPUT_DIR=stale_output_dir, LOCAL_DATA_ROOT=local_data_root)
        with patch("scripts.preflight_check.ALL_CHECKS", [check_output_dir_matches_local_data_root]), \
             patch("scripts.preflight_check.settings", s):
            results = run_checks(skip=[])

        assert len(results) == 1
        assert results[0].name == "output_dir_matches_local_data_root"
        assert results[0].passed
        assert results[0].warning


# ---------------------------------------------------------------------------
# daemon_pid_alive
# ---------------------------------------------------------------------------

class TestDaemonPidAlive:
    """check_daemon_pid_alive() is a WARNING-ONLY diagnostic cross-check that
    sits right next to heartbeat_fresh: heartbeat.txt is written ONLY by
    main_orchestrator.main()'s own lifecycle and is permanently absent under
    a persistent daemon deployment (desktop/orchestrator_daemon.py bypasses
    it entirely), so a stale/missing heartbeat_fresh reading is ambiguous on
    its own. This check answers the question directly: is the daemon
    process itself alive on this host right now, per an externally-verified
    os.kill(pid, 0) probe (pilots.run_status._pid_alive) against
    OUTPUT_DIR/daemon.json -- never a blocking failure.

    Every test uses ``patch("scripts.preflight_check.settings", s)`` (this
    module's shared convention) with OUTPUT_DIR pointed at a private
    ``tmp_path`` subdirectory, and patches ``pilots.run_status.os.kill``
    (never the real OS) to control pid liveness deterministically -- the
    exact isolation pattern already established in
    ``tests/test_run_status.py``.
    """

    def test_no_daemon_json_passes_cleanly_no_warning(self, tmp_path):
        """No daemon.json at all (fresh clone, CI, or an advisory-only
        deployment that never runs the persistent daemon) is not evidence of
        anything wrong -- clean PASS, no warning noise."""
        from scripts.preflight_check import check_daemon_pid_alive

        s = _settings(tmp_path, OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_daemon_pid_alive()

        assert r.passed
        assert not r.warning
        assert r.name == "daemon_pid_alive"
        assert "No daemon.json found" in r.reason

    def test_malformed_json_degrades_to_warning_never_raises(self, tmp_path):
        from scripts.preflight_check import check_daemon_pid_alive

        (tmp_path / "daemon.json").write_text("{not valid json", encoding="utf-8")
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_daemon_pid_alive()  # must not raise

        assert r.passed  # warning, never a blocking FAIL
        assert r.warning is True
        assert "Could not read/parse" in r.reason

    def test_non_dict_json_degrades_to_warning_never_raises(self, tmp_path):
        from scripts.preflight_check import check_daemon_pid_alive

        (tmp_path / "daemon.json").write_text("[1, 2, 3]", encoding="utf-8")
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_daemon_pid_alive()

        assert r.passed
        assert r.warning is True
        assert "Could not read/parse" in r.reason

    def test_live_pid_passes_cleanly_and_explains_heartbeat_ambiguity(self, tmp_path):
        """(the operator's real scenario) A live daemon pid -> clean PASS,
        no warning, and the reason explicitly explains that a stale
        heartbeat_fresh reading alongside this is EXPECTED, not an outage."""
        from scripts.preflight_check import check_daemon_pid_alive
        from pilots import run_status

        payload = {
            "pid": 4242, "state": "started", "interval_seconds": 300,
            "started_at": "2026-08-13T05:00:00+00:00", "stopped_at": None,
            "port": 8601, "pilots_api_port": None,
        }
        (tmp_path / "daemon.json").write_text(json.dumps(payload), encoding="utf-8")
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.settings", s), \
             patch.object(run_status.os, "kill", return_value=None):
            r = check_daemon_pid_alive()

        assert r.passed
        assert not r.warning
        assert "IS alive right now" in r.reason
        assert "4242" in r.reason
        assert "EXPECTED under a daemon deployment" in r.reason

    def test_dead_pid_warns_with_restart_instructions(self, tmp_path):
        """(the operator's other real scenario) A stale daemon.json naming a
        pid that no longer exists -> WARNING naming the pid and giving the
        exact restart command, never a blocking FAIL."""
        from scripts.preflight_check import check_daemon_pid_alive
        from pilots import run_status

        payload = {
            "pid": 9999, "state": "started", "interval_seconds": 300,
            "started_at": "2026-08-13T05:00:00+00:00", "stopped_at": None,
            "port": 8601, "pilots_api_port": None,
        }
        (tmp_path / "daemon.json").write_text(json.dumps(payload), encoding="utf-8")
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.settings", s), \
             patch.object(run_status.os, "kill", side_effect=ProcessLookupError):
            r = check_daemon_pid_alive()

        assert r.passed  # warning, never a blocking FAIL
        assert r.warning is True
        assert "NOT alive" in r.reason
        assert "9999" in r.reason
        assert "python -m desktop.orchestrator_daemon --interval N" in r.reason

    def test_unusable_pid_value_warns_unknown_never_raises(self, tmp_path):
        """A malformed pid (e.g. a string, or missing entirely) is
        unknowable -- CONSTRAINT #4: never collapse to a fabricated
        alive/dead claim; degrades to an honest warning-PASS."""
        from scripts.preflight_check import check_daemon_pid_alive

        payload = {
            "pid": "not-a-pid", "state": "started", "interval_seconds": 300,
            "started_at": "2026-08-13T05:00:00+00:00", "stopped_at": None,
            "port": 8601, "pilots_api_port": None,
        }
        (tmp_path / "daemon.json").write_text(json.dumps(payload), encoding="utf-8")
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.settings", s):
            r = check_daemon_pid_alive()  # must not raise

        assert r.passed
        assert r.warning is True
        assert "Could not determine" in r.reason

    def test_pid_alive_import_raising_degrades_to_warning_never_fail(self, tmp_path):
        """A broken pilots.run_status import/call must not become a new
        failure mode for the go-live gate -- mirrors this file's other
        diagnostic checks' raising-dependency tests."""
        from scripts.preflight_check import check_daemon_pid_alive

        payload = {
            "pid": 4242, "state": "started", "interval_seconds": 300,
            "started_at": "2026-08-13T05:00:00+00:00", "stopped_at": None,
            "port": 8601, "pilots_api_port": None,
        }
        (tmp_path / "daemon.json").write_text(json.dumps(payload), encoding="utf-8")
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.settings", s), \
             patch("pilots.run_status._pid_alive", side_effect=RuntimeError("boom")):
            r = check_daemon_pid_alive()  # must not raise

        assert r.passed
        assert r.warning is True
        assert "Could not probe daemon pid liveness" in r.reason

    def test_included_in_all_checks(self):
        from scripts.preflight_check import ALL_CHECKS, check_daemon_pid_alive
        assert check_daemon_pid_alive in ALL_CHECKS

    def test_not_in_advisory_auto_skip(self):
        """Unlike heartbeat_fresh, this diagnostic is useful regardless of
        ADVISORY_ONLY -- it must not be silently skipped in advisory mode."""
        from scripts.preflight_check import _ADVISORY_AUTO_SKIP
        assert "daemon_pid_alive" not in _ADVISORY_AUTO_SKIP

    def test_run_checks_never_fails_gate_on_dead_daemon_pid(self, tmp_path):
        """End-to-end: a dead daemon pid surfaces in run_checks() results as
        warning=True and does not, by itself, cause main()'s exit code to be
        1 (warnings don't count toward the fail total). ALL_CHECKS is
        patched to just this one check so the test is isolated from every
        other check's environment requirements.
        """
        from scripts.preflight_check import run_checks, check_daemon_pid_alive
        from pilots import run_status

        payload = {
            "pid": 9999, "state": "started", "interval_seconds": 300,
            "started_at": "2026-08-13T05:00:00+00:00", "stopped_at": None,
            "port": 8601, "pilots_api_port": None,
        }
        (tmp_path / "daemon.json").write_text(json.dumps(payload), encoding="utf-8")
        s = _settings(tmp_path, OUTPUT_DIR=tmp_path)
        with patch("scripts.preflight_check.ALL_CHECKS", [check_daemon_pid_alive]), \
             patch("scripts.preflight_check.settings", s), \
             patch.object(run_status.os, "kill", side_effect=ProcessLookupError):
            results = run_checks(skip=[])

        assert len(results) == 1
        assert results[0].name == "daemon_pid_alive"
        assert results[0].passed
        assert results[0].warning
        assert all(r.passed for r in results)  # exit-code-relevant condition
