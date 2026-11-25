# rule_arm_sleeves _utc(NaT) fix: walkthrough (2026-11-25)

`execution/rule_arm_sleeves.py::_utc` checked `isinstance(dt, datetime)` before the `pd.isna` branch, and
`pd.NaT` passes that check. A NaT `source_entry_ts` therefore became a recorded "decision time" in
`_shadow_control_open_at`. The fix adds `if isinstance(dt, datetime) and dt != dt: return None` (NaT is
unequal to itself). The rule-arm sleeve suites pass (165), and against the old code the two former xfails fail.
