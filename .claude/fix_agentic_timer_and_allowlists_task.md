# Task: fix-agentic-timer-and-allowlists (Fix 3 + Fix 4)

Plan: `.claude/fix_agentic_timer_and_allowlists_implementation_plan.md`.
Walkthrough: `.claude/fix_agentic_timer_and_allowlists_walkthrough.md`.

## Fix 3

- [x] (a) Cycle plist: `StartInterval 900` → `StartCalendarInterval`, Mon–Fri every 15 min 09:30–15:30 local (ET assumed, stated in the plist)
- [x] (a) `scripts/agentic_timers.py`: `cycle_times()` / `cycle_schedule()` (source of the entries), `local_tz_matches_schedule()`, `assess(..., local_tz_matches_et=)` problem line
- [x] (a) `scripts/install_agentic_timers.command`: header (hours, ET, re-run after a template change), `--help` range
- [x] (a) Live launchd job NOT installed or reloaded (operator re-runs the installer)
- [x] (b) `agentic_preflight.DEFAULT_STALE_AFTER_MINUTES` 30 → 75 (shared with the gate; gate last start 65 min)
- [x] (b) `robinhood-execution` skill (both copies): unattended override, preflight `queue_stale` replaces the ~30-min hard stop
- [x] (c) `all_intents_gate_blocked` skip + `GateResult.gate_blocked_checks` (`count_gate_blocked_checks`)
- [x] (c) Consumers checked: `agentic_review.py`, `shared/agentic_approvals.py`, Pilots endpoints don't read gate skip reasons; coordinator command text updated

## Fix 4

- [x] rh-strategy-analyst: drop `get_signal_breakdown` (both prefixes), add `claude_ai_investyo` spelling, prose updated
- [x] rh-research-scout: no `news` field (schema, procedure, description); validator rejects non-empty `news`; drop `get_equity_fundamentals` / `get_earnings_results` (3 prefixes)
- [x] rh-risk-manager + rh-trader: `get_regime_status` under `investyo`, `investyo-platform`, `claude_ai_investyo`, plus one sentence each (save to inputs as context)
- [x] `agentic_cycle.allowed_tools()` follows the frontmatter (no code change needed; `TestAllowedTools` passes)

## Tests

- [x] `tests/test_agentic_cycle.py`, `tests/test_agentic_preflight.py`, `tests/test_agentic_timer_installer.py`, `tests/test_agentic_research.py`, `tests/test_rh_agent_tool_allowlists.py`
- [x] Targeted run green (811 passed, 2 skipped) + neighbours (132 passed) + ruff F821/F822/F823/E9 clean

## Docs

- [x] `docs/RUNBOOK.md` (timer hours, reinstall step, queue age, skip reasons, `queue_stale` budget)
- [x] `docs/architecture/execution.md`, `docs/architecture/webapp-and-gui.md`
- [x] `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md`
- [ ] Index edits for files this task may not touch: listed in the walkthrough

## Ship

- [x] Commit, push, PR (not merged)
