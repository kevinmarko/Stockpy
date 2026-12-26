"""scripts/pip_audit_gate.py: a finding passes only while it is listed, unfixed and in date.

No network: the ``pip-audit`` subprocess is replaced by an injected runner that returns a report in
the shape ``pip-audit --format json`` prints.
"""
from __future__ import annotations

import json
import subprocess
from datetime import date, timedelta

import pytest

from scripts import pip_audit_gate as gate

TODAY = date(2026, 12, 24)
REVIEW_BY = date(2027, 1, 23)
LISTED = gate.AuditException("CVE-2026-1", "demo-pkg", "not reachable here", REVIEW_BY)


def _vuln(vuln_id="CVE-2026-1", aliases=(), fix_versions=()):
    return {"id": vuln_id, "aliases": list(aliases), "fix_versions": list(fix_versions),
            "description": "something bad"}


def _report(*vulns, name="demo-pkg"):
    return {"dependencies": [{"name": name, "version": "1.0", "vulns": list(vulns)},
                             {"name": "clean-pkg", "version": "2.0", "vulns": []}],
            "fixes": []}


class Runner:
    """Stands in for ``subprocess.run``; remembers how it was called."""

    def __init__(self, stdout="", returncode=0, raises=None):
        self.stdout, self.returncode, self.raises = stdout, returncode, raises
        self.cmd, self.kwargs = None, None

    def __call__(self, cmd, **kwargs):
        self.cmd, self.kwargs = cmd, kwargs
        if self.raises:
            raise self.raises
        return subprocess.CompletedProcess(cmd, self.returncode, stdout=self.stdout)


def _main(runner, *, exceptions=(LISTED,), today=TODAY, env=None):
    lines: list[str] = []
    code = gate.main(["--pip-audit", "pip-audit@9.9.9", "--path", "/venv/site-packages"],
                     runner=runner, exceptions=exceptions, today=today, env=env,
                     out=lines.append)
    return code, "\n".join(lines)


def _run_report(report, **kwargs):
    found = any(d.get("vulns") for d in report["dependencies"])
    return _main(Runner(json.dumps(report), returncode=1 if found else 0), **kwargs)


class TestWhatPasses:
    def test_clean_environment_passes(self):
        code, _ = _run_report(_report())
        assert code == 0

    def test_listed_unfixed_in_date_finding_passes_and_is_still_printed(self):
        code, text = _run_report(_report(_vuln()))
        assert code == 0
        assert "ALLOWED" in text and "CVE-2026-1" in text and "demo-pkg 1.0" in text
        assert "not reachable here" in text and "2027-01-23" in text

    def test_review_date_itself_is_still_in_date(self):
        code, _ = _run_report(_report(_vuln()), today=REVIEW_BY)
        assert code == 0

    def test_matches_an_alias_and_ignores_package_name_spelling(self):
        vuln = _vuln("GHSA-aaaa-bbbb-cccc", aliases=["CVE-2026-1"])
        code, _ = _run_report(_report(vuln, name="Demo_Pkg"))
        assert code == 0


class TestWhatFails:
    def test_unlisted_finding(self):
        code, text = _run_report(_report(_vuln("CVE-2026-2")))
        assert code == 1 and "BLOCKED" in text and "not on the exception list" in text

    def test_one_unlisted_finding_beside_a_listed_one(self):
        code, _ = _run_report(_report(_vuln(), _vuln("CVE-2026-2")))
        assert code == 1

    def test_listed_id_on_a_different_package(self):
        code, text = _run_report(_report(_vuln(), name="other-pkg"))
        assert code == 1 and "not on the exception list" in text

    def test_listed_finding_once_a_fix_is_released(self):
        code, text = _run_report(_report(_vuln(fix_versions=["1.1"])))
        assert code == 1 and "fix released (1.1)" in text

    def test_listed_finding_after_the_review_date(self):
        code, text = _run_report(_report(_vuln()), today=REVIEW_BY + timedelta(days=1))
        assert code == 1 and "expired on 2027-01-23" in text


class TestFailsClosed:
    """Anything short of a readable report of a non-empty environment is a failure."""

    @pytest.mark.parametrize("stdout, returncode", [
        ("", 1),                                           # network error: no report at all
        ("not json", 0),
        ("[]", 0),
        ('{"fixes": []}', 0),
        ('{"dependencies": []}', 0),                       # wrong --path: nothing was audited
        ('{"dependencies": [{"name": "a", "skip_reason": "x"}]}', 0),   # nothing audited either
        ('{"dependencies": [{"name": "a", "version": "1"}]}', 0),       # no vulns key
        ('{"dependencies": [{"name": "a", "version": "1", "vulns": [{"id": "X"}]}]}', 1),
        ('{"dependencies": [{"name": "a", "version": "1", "vulns": []}]}', 1),  # failed, why?
        ('{"dependencies": [{"name": "a", "version": "1", "vulns": []}]}', 2),
    ])
    def test_unusable_output(self, stdout, returncode):
        code, text = _main(Runner(stdout, returncode))
        assert code == 1 and "pip-audit gate: FAIL" in text

    @pytest.mark.parametrize("error", [
        subprocess.TimeoutExpired("uvx", 1),
        FileNotFoundError("uvx"),
    ])
    def test_pip_audit_could_not_run(self, error):
        code, text = _main(Runner(raises=error))
        assert code == 1 and "pip-audit gate: FAIL" in text

    def test_a_skipped_dependency_is_reported_beside_audited_ones(self):
        report = _report()
        report["dependencies"].append({"name": "local-pkg", "skip_reason": "not on PyPI"})
        code, text = _run_report(report)
        assert code == 0 and "local-pkg" in text and "not on PyPI" in text


class TestCommandAndList:
    def test_runs_the_pinned_tool_with_a_timeout_and_the_given_environment(self):
        runner = Runner(json.dumps(_report()))
        _main(runner, env={"PATH": "/bin"})
        assert runner.cmd[:2] == ["uvx", "pip-audit@9.9.9"]
        joined = " ".join(runner.cmd)
        assert "--format json" in joined and "--aliases on" in joined
        assert "--path /venv/site-packages" in joined
        assert "--ignore-vuln" not in joined  # the decision is made here, not inside pip-audit
        assert runner.kwargs["timeout"] > 0
        assert runner.kwargs["env"] == {"PATH": "/bin"}

    def test_the_committed_exceptions_cover_the_two_known_findings(self):
        """Pinned to the day they were added, so this does not start failing when they expire."""
        report = {"dependencies": [
            {"name": "lightgbm", "version": "4.7.0",
             "vulns": [_vuln("CVE-2026-92786", aliases=["GHSA-fhjh-xqqj-cjf5"])]},
            {"name": "pillow", "version": "13.0.0",
             "vulns": [_vuln("CVE-2026-137940", aliases=["GHSA-rr9w-vmjp-9cg9"])]},
        ]}
        code, _ = _run_report(report, exceptions=gate.EXCEPTIONS)
        assert code == 0

    def test_every_committed_exception_is_complete(self):
        keys = [(e.vuln_id, e.package) for e in gate.EXCEPTIONS]
        assert len(keys) == len(set(keys))
        for e in gate.EXCEPTIONS:
            assert e.vuln_id and e.package and e.reason.strip(), e
            assert isinstance(e.review_by, date), e
