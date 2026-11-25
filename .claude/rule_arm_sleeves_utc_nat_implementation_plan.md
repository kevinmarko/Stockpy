# rule_arm_sleeves _utc(NaT) fix: implementation_plan (2026-11-25)

Coverage wave 2 (#1423) pinned a real paper-sleeve bug as two strict xfails: `_utc(pd.NaT)` returned NaT because
NaT subclasses `datetime`. Plan: treat NaT (the one datetime unequal to itself) as unknown (`None`) in `_utc`,
turn the two xfails into ordinary tests, and add a known-issue write-up. Paper sleeves only, so no real-money effect.
