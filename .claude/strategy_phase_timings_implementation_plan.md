# Strategy phase timings: implementation plan

Measurement only. The strategy step (`StrategyEvalStep`, ~125 s a cycle) logs nothing that says where
its time goes; the cycle-profile skill can say "strategy#1 is slow" and no more. This adds one INFO line
per cycle with serial wall seconds per phase, and teaches the skill to parse it. Results are unchanged.

## Design
- Generalise ProcessingStep's `_PhaseClock` (spans, `close_open`, a lock) and add
  `_StrategyPhaseClock(_PhaseClock)` with the strategy bucket names and line format. ProcessingStep's
  output stays byte-identical (`tests/test_processing_step_phase_timings.py` unchanged).
- `_strategy_phase_timed` decorates `StrategyEvalStep.run` (under `_in_sizing_cycle_cache`). It owns the
  clock, hands it to the body through a ContextVar, and logs the one line from a `finally`. A decorator,
  not a wrapper method, so `inspect.getsource(StrategyEvalStep.run)` still returns the whole body: six
  AST/source guard tests read it.
- Buckets: `paper_features`, `pre_compute`, `pit_snapshot`, `feeds`, `scoring_setup`, `aggregate`,
  `per_symbol`, `post`; sub-spans of `feeds`: `sector_heat`, `trends`, `fmp_analyst`, `fmp_earnings`,
  `fmp_insider`, `fmp_sector`, `fmp_econ`, `attention`.
- Short blocks use `with clock("x"):`. The three long ones (`feeds`, `per_symbol`, `post`, ~100 to 400
  lines) use `clock.start/stop` so the diff is not a whitespace rewrite; `close_open()` in the `finally`
  records a span left open by an exception. No new try/except around any work.
- A phase that never ran is omitted from the line (CONSTRAINT #4). `pit_snapshot` is only timed when a
  snapshot is actually captured (not synthetic, not abandoned, flag on).
- cycle-profile: `STRAT_HEAD_RE`, `Cycle.strategy`, `strategy` in the summary JSON, a `strategy:` render
  line, `strategy.<field>` rows in the baseline diff.

## Documentation
`docs/architecture/signal-engines.md` (Phase telemetry bullet), `docs/architecture/testing.md` (index
line), `.claude/skills/cycle-profile/SKILL.md`. `CLAUDE.md`/`AGENTS.md` untouched (no rule, command or
top-level fact changes). No settings or defaults change.

## Verification
New `tests/test_strategy_eval_step_phase_timings.py`, extended `tests/test_cycle_profile_skill_script.py`,
the strategy/production-steps suites, then `make local-ci ARGS="--profile quick"`.
