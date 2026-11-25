# Rule-arm sleeves recorded NaT as a decision time (2026-11-25)

**Status:** Fixed (2026-11-25). Found by coverage wave 2 (`tests/test_rule_arm_sleeves_coverage_wave2.py`,
previously two strict xfails).

## Symptom

`execution/rule_arm_sleeves.py::_utc` returned `pd.NaT` for `pd.NaT` instead of `None`. `pd.NaT` subclasses
`datetime`, so the `isinstance(dt, datetime)` branch skipped the `pd.isna -> None` check.
`_shadow_control_open_at` then recorded a NaT as a shadow-control leg's decision time for a symbol whose
`source_entry_ts` was unknown, instead of leaving it with no known time (CONSTRAINT #4: unknown is
`None`, not a time-shaped placeholder). Paper sleeves only.

## Fix

`_utc` treats NaT (the one `datetime` unequal to itself) as unknown and returns `None`. Real datetimes
and pandas Timestamps are unchanged. Pinned by `TestUtcAndNumbers::test_nat_is_unknown_none` and the
`_shadow_control_open_at` NaT test; both failed on the old code.
