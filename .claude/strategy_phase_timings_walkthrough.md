# Strategy phase timings: walkthrough

## What changed
- `pipeline/production_steps.py`: `_PhaseClock` gained a lock, `close_open()` and start/stop that swallow
  a failing `perf_counter` (ProcessingStep's line is byte-identical); new `_StrategyPhaseClock`,
  `_strategy_phase_timed` and `_current_strategy_clock`; `StrategyEvalStep.run` is decorated and its body
  gained spans. Nothing else in the body moved (`git diff -w` shows only span lines).
- `.claude/skills/cycle-profile/scripts/cycle_profile.py` and `SKILL.md`: parse and render the new line.

## The line (one INFO per cycle)
`Strategy phases (3 symbols scored, step wall=0.23s; seconds, serial): paper_features=0.01s pre_compute=0.05s feeds=0.03s scoring_setup=0.02s aggregate=0.09s per_symbol=0.01s post=0.02s | feeds: sector_heat=0.00s trends=0.00s fmp_analyst=0.02s fmp_earnings=0.01s fmp_insider=0.01s fmp_sector=0.00s fmp_econ=0.00s attention=0.00s`
(`pit_snapshot` is absent here because the test cycle is synthetic: it did not run.)

## Reading it
Buckets are serial wall seconds and do not sum exactly to the step wall (a few untimed statements sit
between them). The `| feeds:` sub-spans are inside `feeds`; never add them to the buckets.
`scripts/cycle_profile.py --last 3` shows it as a `strategy:` line and, with `--baseline`, as
`strategy.<field>` diff rows.

## Deviations and notes
- The long blocks use `clock.start/stop`, not `with`, to keep the diff reviewable (see the plan).
- The timer is a decorator so the source-inspecting guard tests keep seeing the whole `run` body.
- Sector selection is inside `feeds` but has no sub-span (the sub-key list was fixed in the design).
