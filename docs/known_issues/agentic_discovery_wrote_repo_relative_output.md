# Agentic-discovery skill wrote candidates to a repo-relative `output/`

**Status:** Fixed (2026-11-16; found 2026-10-05) for the skill instructions; staleness is now logged. The stray file is left for the operator.

## Symptom
On 2026-09-01 the `agentic-discovery` skill ran and wrote 25 real candidates, but the pipeline's
discovered-candidate source never changed: the file it reads was still dated 2026-08-20. Scan configs
edited in the webapp likewise never reached the skill.

## Root cause
`.claude/skills/agentic-discovery/SKILL.md` (and its `.agents/` mirror) told the agent to read
`output/scan_configs.json` and write `output/scan_candidates.json` -- repo-relative paths. The code reads
and writes `settings.OUTPUT_DIR` (`~/.stockpy_local/output` by default): `pilots/discovery.py::_default_path`
(used by `pipeline/advisory_inputs.py::build_universe_detailed`, step 3), `ScanConfigStore`'s default path,
and `execution/kill_switch.py::KILL_SWITCH_FILE`. Nothing warned that the file was weeks old.

## Fix
- SKILL.md (both copies) now has a "File locations" section: resolve `<OUTPUT_DIR>` with
  `.venv/bin/python3 -c "from settings import settings; print(settings.OUTPUT_DIR)"` (from the repo root), use it for
  `scan_configs.json`, `scan_candidates.json` and `KILL_SWITCH`, never repo-relative `output/`.
  `watchlist.txt` is documented as relative to the daemon's working directory (the checkout root).
- `build_universe_detailed` logs a WARNING (age + file path) when the candidates' `generated_at` is older
  than `_DISCOVERY_STALE_AFTER_DAYS = 7`, or is missing/unparseable while candidates exist. Observability
  only: stale candidates still merge exactly as before; the check never raises.
- Tests: `tests/test_advisory_inputs_discovery_staleness.py`.

## Expect the warning on the first cycle after merge
On 2026-11-16 the live `~/.stockpy_local/output/scan_candidates.json` has `generated_at`
2026-11-02T13:13Z (14 days old), so the daemon will log the new WARNING on its first cycle after a
restart until the scan file is refreshed. That is the warning working, not a regression.

## Left for the operator
A stray `<repo>/output/scan_candidates.json` dated 2026-09-01 (25 candidates) remains in the main
checkout. Whether to move it to `~/.stockpy_local/output/scan_candidates.json` (which would add those
symbols to the tracked universe) is an operator decision; nothing under `~/.stockpy_local` or the main
checkout's `output/` was touched.
