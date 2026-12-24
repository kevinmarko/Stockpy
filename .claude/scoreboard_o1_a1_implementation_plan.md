# Scoreboard rows for studies O1 and A1: plan

**Goal:** show the options shadow study (O1) and the agent paper test (A1) on Strategies > Experiments >
Scoreboard. Operator asked for it on 2026-12-24. Read-only; no trading behavior changes.

## Design
- New sixth section `standalone_study` ("Options and agent studies") in `pilots/lab_scoreboard.py`, one row per study.
- Each study is its own source (`options_shadow`, `agent_paper`), so one failing never blanks the other.
- No second computation: rows are built from the status functions behind the existing commands. O1's `status()`
  moves from `scripts/options_shadow_status.py` (which re-execs on import) to `execution/options_shadow_status.py`;
  the script keeps its output. A1's `status()` gains closed and open counts per arm.
- New row key `facts: [{label, value, reason}]` for the operating counts (days recorded, days missed). Empty on
  every other row.

## No peeking
Counts, dates and status only. `realized_pnl` is always null with a reason, `verdict` always null (no read script
exists yet). Never sent: `d_pct`, `d_raw_pct`, strikes, an arm's value, costs, `marks.jsonl` values.

## Honesty
- Unreadable source: status `unavailable`, null counts, a reason. Never 0.
- A1's verdict date is projected from the usable days so far and says so. O1 has "24 closed put trades or
  2029-01-31, whichever is first", so no exact date is given, only the latest one.
- Switched off: `paused`.

## Files
`pilots/lab_scoreboard.py`, `execution/options_shadow_status.py` (new), `execution/options_shadow_rules.py` (read
constants), `scripts/options_shadow_status.py`, `execution/agent_paper.py`, `api/pilots_api.py` (docstring),
`webapp/src/api/{types,mock}.ts`, `webapp/src/components/LabScoreboard.tsx`, tests for each.

## Documentation step
`docs/architecture/{observability-and-apis,webapp-and-gui,testing}.md`, `docs/HOW_TO_GUIDE.md`, `docs/RUNBOOK.md`
3.39 and 3.40; regenerate the settings census and liveness files. CLAUDE.md needs no change.
