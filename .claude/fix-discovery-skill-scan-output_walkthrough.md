# fix-discovery-skill-scan-output: walkthrough
Changed `skills/discovery_skill.py` (output path/atomic write/timestamp, score coercion),
`tests/test_discovery_skill.py` (13 tests), and added the known-issue doc. Did not touch
`pilots/discovery.py`, `pipeline/advisory_inputs.py` or the agentic-discovery SKILL.md.

Rebased 2026-11-16 from f6a99f49 onto current `origin/main`. Only conflict: the
`docs/known_issues/README.md` table (main had added rows at the same spot); kept every row and put
this one at the top. Re-checked against current code: nothing else calls `run_scan` or reads its
output; `main_orchestrator.py` (the only snapshot writer) emits `score` via `safe_float`, so `None`
scores really occur and the `None` handling matters. Refreshed the module docstring's stale
references (deleted GUI tab, Google Sheets, `reporting/state_snapshot.py` as writer).
