# cycle-profile skill: implementation plan

Branch `cycle-profile-skill`. Tier: `.claude/` config, docs and test-only (no runtime code), so the gate is
the targeted tests, not `make local-ci`.

## Why
A session of manual greps on the daemon log (`~/.stockpy_local/logs/investyo.log`) found the CNN-LSTM model
cache (#1650), Kelly once per cycle (#1654), the analyst-feed refresh stampede (#1655) and the ledger
prefetch. Turn that workflow into a project skill with a bundled script so the next agent runs one command.

## Deliverables
1. `.claude/skills/cycle-profile/SKILL.md`: triggers, run-on-the-Mac workflow, how to pick and compare cycles,
   how to read each table, mapping a finding to code with `git grep`, the CLAUDE.md performance rules,
   what not to do, report format.
2. `.claude/skills/cycle-profile/scripts/cycle_profile.py`: stdlib-only (3.9+), read-only. Cycles are
   delimited by `Daemon memory (timer wake)` and `Daemon memory (after run <uuid>)`; an incomplete cycle has
   no end. Steps keep log order and an occurrence index; steps that finished just before `run_pipeline` and
   add up to its seconds are marked nested and left out of the top-level sum. Parses the forecasting and
   ledger phase lines, budget warnings, memory, errors, and normalized message templates ("floods") with a
   per-symbol flag (count >= 0.8 x symbols) split into identical-text and symbol-naming. Baseline diff per
   step, forecasting field and flood template. `--json`.
3. `tests/test_cycle_profile_skill_script.py`: synthetic logs in `tmp_path`, the real sample cycle from
   the live log, and the cases listed in the walkthrough.
4. `.claude/skills/cycle-profile/evals/`: three cases in the skill-creator layout (`slow-strategy-step`,
   `before-after-fix`, `per-symbol-log-flood`), synthetic fixture logs in `files/`, graders with concrete
   assertions. The lead runs them; they are not run here.
5. Docs: one entry in the skills list in `docs/architecture/simulation-eval-reporting.md`.
   `CLAUDE.md` / `AGENTS.md` are not touched: no rule, command or top-level fact changed.

## Verification
`.venv/bin/python -m pytest tests/test_cycle_profile_skill_script.py tests/test_claude_artifact_naming.py
tests/test_skill_directory_parity.py -q -n 6`, and `ruff check` (bug rules) on the new Python files.

## Out of scope
No changes to logging in the pipeline, no new settings, no network, no Mac access from the authoring session.
