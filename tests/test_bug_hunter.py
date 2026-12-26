"""
Unit tests for scripts/bug_hunter.py CLI runner.
"""

import contextlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, MagicMock

import pytest

# Ensure project root is in sys.path
ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts import bug_hunter
from scripts.bug_hunter import (
    scan_known_issues_and_incidents,
    run_static_ast_audit,
    run_webapp_typecheck,
    run_preflight_check,
    run_pytest_verification,
    check_validation_reports,
    get_python_cmd,
    SEVERITY_LEVELS,
    FAIL_STATUSES,
)


def _run_main(*, preflight="PASS", pytest_="PASS", webapp="PASS", ast="PASS", gravity="PASS",
              findings=(), extra_args=()):
    """Run the real ``bug_hunter.main()`` with its slow steps replaced by fixed results.
    Returns ``(exit_code, json_report)``."""
    results = {
        "run_static_ast_audit": {"status": ast, "findings": list(findings)},
        "run_webapp_typecheck": {"status": webapp},
        "run_preflight_check": {"status": preflight},
        "run_pytest_verification": {"status": pytest_},
        "run_gravity_audit": {"status": gravity},
        "check_validation_reports": {"status": "PASS"},
    }
    with tempfile.TemporaryDirectory() as folder, contextlib.ExitStack() as stack:
        for name, result in results.items():
            stack.enter_context(patch.object(bug_hunter, name, return_value=result))
        report = Path(folder) / "report.json"
        stack.enter_context(patch.object(sys, "argv", ["bug_hunter.py", "--json", str(report), *extra_args]))
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        try:
            bug_hunter.main()
        except SystemExit as done:
            return done.code, json.loads(report.read_text(encoding="utf-8"))
    raise AssertionError("main() returned without exiting")


class TestSeverityModel(unittest.TestCase):
    """Verify severity level hierarchy and constants."""

    def test_severity_levels_hierarchy(self):
        """Severity levels must be strictly ordered CRITICAL > HIGH > MEDIUM > LOW > NONE."""
        self.assertGreater(SEVERITY_LEVELS["CRITICAL"], SEVERITY_LEVELS["HIGH"])
        self.assertGreater(SEVERITY_LEVELS["HIGH"], SEVERITY_LEVELS["MEDIUM"])
        self.assertGreater(SEVERITY_LEVELS["MEDIUM"], SEVERITY_LEVELS["LOW"])
        self.assertEqual(SEVERITY_LEVELS["NONE"], 0)

    def test_fail_statuses_includes_error(self):
        """FAIL_STATUSES must include both FAIL and ERROR so crashes are not silent."""
        self.assertIn("FAIL", FAIL_STATUSES)
        self.assertIn("ERROR", FAIL_STATUSES)
        self.assertNotIn("PASS", FAIL_STATUSES)
        self.assertNotIn("SKIPPED", FAIL_STATUSES)


class TestKnownIssuesScanner(unittest.TestCase):
    """Verify known issues and incident log indexing."""

    def test_scan_known_issues_and_incidents(self):
        """Indexing should find docs/known_issues/ documents and incident log."""
        res = scan_known_issues_and_incidents(ROOT_DIR)
        self.assertEqual(res["status"], "PASS")
        self.assertIn("known_issue_documents_count", res)
        self.assertGreaterEqual(res["known_issue_documents_count"], 0)
        self.assertTrue(res["incident_log_present"])

    def test_scan_nonexistent_directory(self):
        """Indexing a non-existent root should handle gracefully."""
        dummy = ROOT_DIR / "nonexistent_xyz_dir"
        res = scan_known_issues_and_incidents(dummy)
        self.assertEqual(res["status"], "PASS")
        self.assertEqual(res["known_issue_documents_count"], 0)
        self.assertFalse(res["incident_log_present"])


class TestStaticAudit(unittest.TestCase):
    """Verify AST auditor invocation."""

    def test_run_static_ast_audit_structure(self):
        """AST audit result must have status and findings list."""
        res = run_static_ast_audit(ROOT_DIR, include_tests=False)
        self.assertIn("status", res)
        self.assertIn("findings", res)
        self.assertIsInstance(res["findings"], list)

    def test_run_static_ast_audit_missing_script(self):
        """AST audit should return ERROR if auditor script is missing."""
        dummy = ROOT_DIR / "nonexistent_xyz_dir"
        res = run_static_ast_audit(dummy)
        self.assertEqual(res["status"], "ERROR")
        self.assertIn("not found", res.get("message", ""))


class TestWebappTypecheck(unittest.TestCase):
    """Verify webapp typecheck handling."""

    def test_run_webapp_typecheck_nonexistent_dir(self):
        """Webapp typecheck should return SKIPPED for missing directory."""
        dummy = ROOT_DIR / "nonexistent_xyz_dir"
        res = run_webapp_typecheck(dummy)
        self.assertEqual(res["status"], "SKIPPED")


class TestPreflightCheck(unittest.TestCase):
    """Verify preflight check invocation."""

    def test_run_preflight_check_structure(self):
        """Preflight check result must have status field."""
        res = run_preflight_check(ROOT_DIR)
        self.assertIn("status", res)
        self.assertIn(res["status"], ("PASS", "FAIL", "ERROR"))

    def test_run_preflight_check_missing_script(self):
        """Preflight check should return ERROR if script is missing."""
        dummy = ROOT_DIR / "nonexistent_xyz_dir"
        res = run_preflight_check(dummy)
        self.assertEqual(res["status"], "ERROR")


class TestGetPythonCmd(unittest.TestCase):
    """Verify Python interpreter discovery logic."""

    def test_get_python_cmd_returns_list(self):
        """get_python_cmd must return a non-empty list of strings."""
        cmd = get_python_cmd(ROOT_DIR)
        self.assertIsInstance(cmd, list)
        self.assertGreater(len(cmd), 0)
        self.assertIsInstance(cmd[0], str)

    def test_get_python_cmd_fallback_to_sys_executable(self):
        """When no .venv exists, should fall back to sys.executable."""
        dummy = Path(tempfile.mkdtemp())
        try:
            cmd = get_python_cmd(dummy)
            self.assertEqual(cmd, [sys.executable])
        finally:
            dummy.rmdir()

    def test_get_python_cmd_prefers_venv(self):
        """When .venv/bin/python3 exists, should prefer it over sys.executable."""
        dummy = Path(tempfile.mkdtemp())
        try:
            venv_bin = dummy / ".venv" / "bin"
            venv_bin.mkdir(parents=True)
            venv_py3 = venv_bin / "python3"
            venv_py3.touch()
            cmd = get_python_cmd(dummy)
            self.assertEqual(cmd, [str(venv_py3)])
        finally:
            venv_py3.unlink()
            venv_bin.rmdir()
            (dummy / ".venv").rmdir()
            dummy.rmdir()


class TestValidationReports(unittest.TestCase):
    """Verify validation report staleness checker."""

    def test_check_validation_reports_missing_output_dir(self):
        """Should return SKIPPED if output/ does not exist."""
        dummy = ROOT_DIR / "nonexistent_xyz_dir"
        res = check_validation_reports(dummy)
        self.assertEqual(res["status"], "SKIPPED")

    def test_check_validation_reports_structure(self):
        """Result must contain stale and failing lists."""
        res = check_validation_reports(ROOT_DIR)
        self.assertIn("status", res)
        self.assertIn("stale", res)
        self.assertIn("failing", res)
        self.assertIsInstance(res["stale"], list)
        self.assertIsInstance(res["failing"], list)


class TestOverallPassLogic(unittest.TestCase):
    """Verify the overall_pass gate logic catches all failure modes.

    These tests validate that the critical bugs (preflight ignored,
    ERROR treated as PASS) are fixed.
    """

    def _compute_overall_pass(self, preflight_status, pytest_status,
                              webapp_status, ast_status, gravity_status,
                              high_critical_count=0):
        """The real main()'s verdict for these step results (comprehensive mode, so the
        Gravity step counts)."""
        findings = [{"severity": "HIGH", "module": "m", "message": "x"}] * high_critical_count
        code, report = _run_main(preflight=preflight_status, pytest_=pytest_status,
                                 webapp=webapp_status, ast=ast_status,
                                 gravity=gravity_status, findings=findings)
        self.assertEqual(code, 0 if report["overall_pass"] else 1)
        return report["overall_pass"]

    def test_all_pass(self):
        """All PASS statuses should yield overall PASS."""
        self.assertTrue(self._compute_overall_pass(
            "PASS", "PASS", "PASS", "PASS", "PASS"))

    def test_preflight_fail_causes_overall_fail(self):
        """Preflight FAIL must cause overall FAIL (Bug 1 regression test)."""
        self.assertFalse(self._compute_overall_pass(
            "FAIL", "PASS", "PASS", "PASS", "PASS"))

    def test_preflight_error_causes_overall_fail(self):
        """Preflight ERROR must cause overall FAIL (Bug 2 regression test)."""
        self.assertFalse(self._compute_overall_pass(
            "ERROR", "PASS", "PASS", "PASS", "PASS"))

    def test_pytest_error_causes_overall_fail(self):
        """Pytest ERROR (crash/timeout) must cause overall FAIL."""
        self.assertFalse(self._compute_overall_pass(
            "PASS", "ERROR", "PASS", "PASS", "PASS"))

    def test_webapp_error_causes_overall_fail(self):
        """Webapp ERROR must cause overall FAIL."""
        self.assertFalse(self._compute_overall_pass(
            "PASS", "PASS", "ERROR", "PASS", "PASS"))

    def test_ast_error_causes_overall_fail(self):
        """AST audit ERROR must cause overall FAIL."""
        self.assertFalse(self._compute_overall_pass(
            "PASS", "PASS", "PASS", "ERROR", "PASS"))

    def test_gravity_fail_causes_overall_fail(self):
        """Gravity AI FAIL must cause overall FAIL."""
        self.assertFalse(self._compute_overall_pass(
            "PASS", "PASS", "PASS", "PASS", "FAIL"))

    def test_skipped_does_not_cause_failure(self):
        """SKIPPED statuses should NOT cause overall FAIL."""
        self.assertTrue(self._compute_overall_pass(
            "PASS", "PASS", "SKIPPED", "PASS", "SKIPPED"))

    def test_high_findings_cause_failure(self):
        """High/Critical AST findings must cause overall FAIL even if status is PASS."""
        self.assertFalse(self._compute_overall_pass(
            "PASS", "PASS", "PASS", "PASS", "PASS", high_critical_count=3))


class TestJsonReportOutput(unittest.TestCase):
    """Verify --json report file generation."""

    def test_every_step_result_lands_in_the_report(self):
        code, report = _run_main(webapp="FAIL", extra_args=("--quick",))
        scans = report["scans"]
        self.assertEqual((code, report["overall_pass"], report["quick"]), (1, False, True))
        self.assertIn("timestamp", report)
        self.assertEqual(
            {k: scans[k]["status"] for k in ("ast_audit", "webapp_typecheck", "preflight", "pytest")},
            {"ast_audit": "PASS", "webapp_typecheck": "FAIL", "preflight": "PASS", "pytest": "PASS"})
        self.assertEqual(scans["gravity_audit"]["status"], "SKIPPED")
        self.assertEqual(scans["validation_reports"]["status"], "SKIPPED")
        self.assertGreater(scans["known_issues"]["known_issue_documents_count"], 0)

    # The end-to-end run starts an AST audit, an npm typecheck, preflight and three test files
    # (about 26 s). It runs in the pr and nightly tiers, and whenever bug_hunter.py's own tests
    # are run without a marker filter.
    @pytest.mark.slow
    def test_json_report_writes_valid_file(self):
        """Running bug_hunter with --json should produce valid JSON with expected keys."""
        with tempfile.NamedTemporaryFile(suffix=".json", delete=False) as tmp:
            tmp_path = tmp.name

        try:
            import subprocess
            # `bug_hunter.py --quick` internally budgets up to 120s for its own
            # AST-audit subprocess step alone (see run_static_ast_audit's own
            # `timeout=120`) -- an outer deadline of 60s here could never
            # reliably wait out a legitimately-slow-but-still-passing internal
            # step, and a local zero-contention run already measures ~49s,
            # leaving under 20% headroom before a normal CI-runner slowdown
            # (shared/loaded hosts) tips this over. Matches this test's own
            # 60s->measured-49s margin problem, not anything scaling with a
            # PR's diff size -- the AST audit scans the whole tree regardless.
            res = subprocess.run(
                [sys.executable, str(ROOT_DIR / "scripts" / "bug_hunter.py"),
                 "--quick", "--json", tmp_path, "--fail-on", "NONE"],
                capture_output=True, text=True, timeout=180, cwd=str(ROOT_DIR)
            )
            self.assertTrue(Path(tmp_path).exists(),
                            "JSON report file should be created")
            with open(tmp_path, "r") as f:
                data = json.load(f)
            self.assertIn("timestamp", data)
            self.assertIn("scans", data)
            self.assertIn("overall_pass", data)
            self.assertIn("ast_audit", data["scans"])
        finally:
            Path(tmp_path).unlink(missing_ok=True)


if __name__ == "__main__":
    unittest.main()
