# Naive gate significance test: walkthrough
A model forecast is now published only if its edge over "no change" passes a significance test as well as the 0.5%
margin. The rule, the failed first simulation, the correction and the passing second run are in
`.claude/naive_gate_significance_implementation_plan.md`; how it works is in `docs/architecture/signal-engines.md`.
Changed default: `FORECAST_NAIVE_GATE_MAX_P_VALUE = 0.05` (new). Set it to `1.0` to go back to the margin-only rule.
Also fixed: `test_library_builder_takes_an_injected_tracker` failed when run just after midnight ET with a clock
change in its 60-day window. F1, F2 and the frozen lab reads do not use this gate.
