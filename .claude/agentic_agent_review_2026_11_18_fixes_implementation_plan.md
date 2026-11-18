# Agentic trading agent review fixes (2026-11-18) — implementation plan

Source: the xhigh `/code-review` of the four-agent Robinhood cycle (15 findings).
Feature freeze: every item is a bug fix, safety fix, test or doc change (allowed).
No new settings flags; new limits are code constants.

## Work split (5 agents, disjoint files, shared interfaces fixed up front)

| Agent | Owns | Findings |
|---|---|---|
| A cycle | `execution/agentic_cycle.py` | 1 concurrent cycles, 5 verify-queue re-checks, 10 fail_cycle guard, 11 same-day pending cap, (3) gate uses checked ledger reads |
| B preflight+ledger | `execution/agentic_preflight.py`, `execution/receipts_store.py` | 2 soft halt, 3 ledger fail-open, 13 unique temp file, 15 day-P&L computed twice |
| C capture | `execution/agentic_inputs.py`, `.claude/hooks/capture_agentic_mcp.sh` | 8 fenced-JSON extraction, 7 (writer side) assemble manifest, 12 hook fast path |
| D research+tools | `execution/agentic_research.py`, `investyo_mcp_server.py` | 7 (validator side), 14 per-symbol research verdict, 9 regime/recommendation as-of |
| E agents+guard | `.claude/agents/rh-*.md`, `.claude/commands/rh-agentic-cycle.md`, `.claude/skills/robinhood-execution/SKILL.md`, `.claude/settings.json`, new `execution/agentic_order_guard.py` + `.claude/hooks/guard_agentic_orders.sh` | 4 order-power tools gated in code during a cycle, 6 `--queue "$QUEUE"`, wiring of 14 |

### Interfaces
- B: `receipts_store.read_placed_ledger_checked(output_dir=None)` and
  `read_approval_events_checked(output_dir=None)` → `(records, error)`; `error` is
  None when the file is fine or absent, a string when it exists but can't be read.
  `_read_jsonl` decodes line by line (one bad byte loses one line, not the file).
- C: `agentic_inputs.verify_assembled(run_dir, name) -> Optional[str]` (None = the
  file is exactly what `assemble` wrote from captured responses).
- D: `agentic_research validate` output adds `research_errors_by_symbol`,
  `research_required_ok`.
- A: `verify_queue` refuses on hard kill switch, and on a settings mode that no
  longer allows the cycle's mode; reports `soft_halt_active`.

## Verification
Targeted `tests/test_agentic_*`, `tests/test_receipts_store.py`,
`tests/test_investyo_mcp_server.py`, `tests/test_rh_agent_tool_allowlists.py`, then
`make local-ci --profile quick` (or the fullest gate the container can run).

## Documentation step
- `docs/architecture/execution.md` (agentic cycle, preflight, guard hook).
- `docs/RUNBOOK.md` agentic section (new skip/refusal codes, guard hook denials).
- `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md` (guard hook closes the coordinator gap).
- `CLAUDE.md`/`AGENTS.md` Robinhood bullet: the guard hook.
- `docs/architecture/testing.md` for the new test files.
- Walkthrough + task tracker under `.claude/agentic_agent_review_2026_11_18_fixes_*`.
