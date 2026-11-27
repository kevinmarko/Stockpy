"""Pins the lab scheduler's launchd timer (scripts/com.investyo.lab-scheduler.plist).

It must run scripts/lab_scheduler.py (never a dry run) Tuesday to Saturday at
02:30, after the nightly local CI and before the daemon's 04:00 window, never on
Sunday (the weekly-edgar job shares the SEC throttle) and never at load.
"""
from __future__ import annotations

import plistlib
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
PLIST = REPO / "scripts" / "com.investyo.lab-scheduler.plist"


def _load():
    with PLIST.open("rb") as fh:
        return plistlib.load(fh)


def test_label_matches_and_never_runs_at_load():
    p = _load()
    assert p["Label"] == "com.investyo.lab-scheduler"
    assert p["RunAtLoad"] is False


def test_runs_tuesday_to_saturday_at_0230():
    slots = _load()["StartCalendarInterval"]
    assert sorted(s["Weekday"] for s in slots) == [2, 3, 4, 5, 6]
    assert all((s["Hour"], s["Minute"]) == (2, 30) for s in slots)


def test_runs_the_scheduler_for_real_and_it_exists():
    cmd = _load()["ProgramArguments"][-1]
    assert "scripts/lab_scheduler.py" in cmd and "--dry-run" not in cmd
    assert (REPO / "scripts" / "lab_scheduler.py").exists()
