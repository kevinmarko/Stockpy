# fix-discovery-skill-scan-output: implementation plan
Bug-fix tier. `skills/discovery_skill.py::run_scan` wrote `output/scan_candidates.json` (CWD-relative),
colliding with the universe-feeding artifact. Plan: write `settings.OUTPUT_DIR/advisory_scan_results.json`
atomically with `generated_at`; make missing/NaN scores `None` (never 0.0) and excluded by `min_score`;
update tests; docs: `docs/known_issues/discovery_skill_clobbers_scan_candidates.md` + README row.
No CLAUDE.md change needed (no rule/command change).
