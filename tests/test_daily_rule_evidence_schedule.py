"""Pins the daily rule-evidence launchd timer (scripts/com.investyo.daily-rule-evidence.plist).

It must run, weekdays after the close, exactly the two A/B/C evidence scripts
(the entry-decision outcome fill, then the rule-study report), never at load,
and both scripts must exist. Every plist under scripts/ is also linted by
tests/test_nightly_local_ci_schedule.py.
"""
from __future__ import annotations

import plistlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLIST = REPO / "scripts" / "com.investyo.daily-rule-evidence.plist"


def _load():
    with PLIST.open("rb") as fh:
        return plistlib.load(fh)


def test_label_matches_the_file_name_and_never_runs_at_load():
    p = _load()
    assert p["Label"] == "com.investyo.daily-rule-evidence"
    assert p["RunAtLoad"] is False


def test_runs_weekdays_after_the_close():
    slots = _load()["StartCalendarInterval"]
    assert sorted(s["Weekday"] for s in slots) == [1, 2, 3, 4, 5]
    assert all((s["Hour"], s["Minute"]) == (18, 15) for s in slots)


def test_runs_the_fill_then_the_report_then_the_promotion_and_all_exist():
    cmd = _load()["ProgramArguments"][-1]
    fill = cmd.index("scripts/fill_entry_decision_outcomes.py")
    report = cmd.index("scripts/rule_study_report.py")
    promotion = cmd.index("scripts/rule_study_promotion.py")
    assert fill < report < promotion  # the report freezes the read the promotion acts on
    assert "--dry-run" not in cmd
    for name in ("fill_entry_decision_outcomes.py", "rule_study_report.py", "rule_study_promotion.py"):
        assert (REPO / "scripts" / name).is_file()


def test_logs_go_under_the_local_data_root_output():
    p = _load()
    for key in ("StandardOutPath", "StandardErrorPath"):
        assert "/.stockpy_local/output/scheduled_rule_evidence." in p[key]
