# discovery_skill.run_scan clobbered the scan_candidates.json name

**Status:** Fixed and live (commits 11aa46783 and b4fba2575 on `main`, 2026-11-16; running since the 2026-11-19 13:21 ET daemon restart). Found 2026-10-05.

## Problem
`skills/discovery_skill.py::run_scan` is not market discovery: it filters signals already in
`state_snapshot.json`, i.e. symbols already in the tracked universe. Yet it wrote a CWD-relative
`output/scan_candidates.json`, the same filename the universe builder reads
(`pilots/discovery.py::_default_path()` = `settings.OUTPUT_DIR / "scan_candidates.json"`, consumed by
`pipeline/advisory_inputs.py::build_universe_detailed`). Run from the repo with a matching output dir it
would have overwritten the real discovery artifact written by the `agentic-discovery` skill, with a
different schema (`recommendation` instead of `action`, no `generated_at`).

Separately, `_db_advisory_scores` turned a missing/NaN score into `0.0` (`float(sig.get("score", 0.0) or 0.0)`),
violating CONSTRAINT #4.

## Fix
- `run_scan` writes `settings.OUTPUT_DIR / "advisory_scan_results.json"` atomically (temp + `os.replace`)
  with a UTC `generated_at`. It never writes `scan_candidates.json`. The module docstring now states it
  re-ranks the current universe and is not a source of new symbols.
- A missing, None, NaN or non-numeric score is now `None` and never passes a `min_score` filter.
- Tests: `tests/test_discovery_skill.py` (new path, missing-score handling, no `scan_candidates.json`
  write, `generated_at`).
