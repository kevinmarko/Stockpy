"""Pins the daily rule-evidence launchd timer (scripts/com.investyo.daily-rule-evidence.plist).

It must run, weekdays after the close, the entry-decision outcome fill, the
rule-study report, the promotion, the rule-study queue and then M1's read
(report only), never at load, and every script must exist. Every plist under scripts/ is also linted by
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


def test_runs_fill_report_promotion_queue_then_m1_and_all_exist():
    cmd = _load()["ProgramArguments"][-1]
    fill = cmd.index("scripts/fill_entry_decision_outcomes.py")
    report = cmd.index("scripts/rule_study_report.py")
    promotion = cmd.index("scripts/rule_study_promotion.py")
    queue = cmd.index("scripts/rule_study_queue.py")
    m1 = cmd.index("scripts/module_sleeve_read.py")
    assert fill < report < promotion  # the report freezes the read the promotion acts on
    # The queue runs after the promotion, so an adoption that changes a control is
    # in force when an activation records the controls; and after the report, which
    # freezes the read that frees a slot.
    assert promotion < queue < m1  # M1 is report only and independent: last
    assert cmd.count("scripts/module_sleeve_read.py") == 1 and cmd.count("scripts/rule_study_queue.py") == 1
    assert "--dry-run" not in cmd and "--status" not in cmd
    for name in ("fill_entry_decision_outcomes.py", "rule_study_report.py", "rule_study_promotion.py",
                 "rule_study_queue.py", "module_sleeve_read.py"):
        assert (REPO / "scripts" / name).is_file()


def test_logs_go_under_the_local_data_root_output():
    p = _load()
    for key in ("StandardOutPath", "StandardErrorPath"):
        assert "/.stockpy_local/output/scheduled_rule_evidence." in p[key]
