# Walkthrough
Skill docs now point at `settings.OUTPUT_DIR`; `build_universe_detailed` logs a WARNING for candidates older than 7 days or undated. No change to universe membership. Stray `<repo>/output/scan_candidates.json` (2026-09-01) untouched -- operator decision.

Rebased onto origin/main on 2026-11-16: kept main's `_agentic_held_symbols` and the SKILL.md "never run inside `/rh-agentic-cycle`" paragraph and `load_watchlist()` wording; the `.agents/` copy keeps main's porting preamble and its pre-existing omission of that paragraph. The resolve command now uses `.venv/bin/python3` per the skill's own rule. The live candidates file is 14 days old today, so the warning will fire on the next cycle.
