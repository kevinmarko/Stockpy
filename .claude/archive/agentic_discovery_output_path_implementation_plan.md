# Agentic discovery output path fix -- implementation plan
1. SKILL.md (.claude + .agents): resolve real OUTPUT_DIR; no repo-relative `output/`.
2. `pipeline/advisory_inputs.py`: `_DISCOVERY_STALE_AFTER_DAYS = 7`, WARN-only staleness check; universe unchanged; never raises.
3. Tests: `tests/test_advisory_inputs_discovery_staleness.py`.
4. Docs: `docs/known_issues/agentic_discovery_wrote_repo_relative_output.md` + README row. CLAUDE.md unchanged (no rule/command change).
