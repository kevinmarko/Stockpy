# Agentic trading agent review fixes (2026-11-18) — walkthrough

Plan: `.claude/agentic_agent_review_2026_11_18_fixes_implementation_plan.md`.
Source: an xhigh `/code-review` of the four-agent Robinhood cycle, its backend
modules and the app MCP tools the agents call (15 findings). Every item is a bug
or safety fix (allowed under the feature freeze); new limits are code constants,
no new settings flags. Built by five parallel agents on disjoint files, then
integrated and verified as one change.

## What changed, by finding

| # | Finding | Fix | Where |
|---|---|---|---|
| 1 | A manual cycle never held the single-flight lock and the gate never looked for another running cycle, so the timer could start a concurrent cycle on a newer queue | Gate input `running_run_id` → `cycle_in_progress`; manual `begin` holds `cycle.lock` around gate + start; a `running` cycle older than the 30-min launch timeout + 15 min is a zombie (ignored, logged, never rewritten) | `execution/agentic_cycle.py` |
| 2 | SOFT_HALT (blocks risk-increasing BUYs at the daemon gate) was ignored on the agentic path for up to 75 min | Preflight `soft_halt_active` BUY veto (`soft_halt_active` code, SELLs pass; unreadable sentinel = active); verify-queue reports it; the order guard denies BUYs | `execution/agentic_preflight.py`, `execution/agentic_order_guard.py` |
| 3 | `_read_jsonl` returned `[]` for an unreadable ledger (one non-UTF-8 byte voided the whole file), so the duplicate check failed open | Line-by-line decoding (one bad line lost, not the file); `read_placed_ledger_checked` / `read_approval_events_checked` → `(records, error)`; preflight run blocker `ledger_unreadable`; gate's `handled_intent_keys` returns None on error | `execution/receipts_store.py`, preflight, cycle |
| 4 | `--allowedTools` pre-approves the union of the agents' tools for the headless coordinator, so order power wasn't confined to rh-trader | `PreToolUse` guard hook: during a cycle only a `place_equity_order` that exactly matches a passed verdict of that run's preflight is allowed; decline/cancel/exercise/other place denied; fail closed (`onFailure: block`, exit 2 when no interpreter) | `execution/agentic_order_guard.py`, `.claude/hooks/guard_agentic_orders.sh`, `.claude/settings.json` |
| 5 | verify-queue didn't re-check the settings mode or kill switch | Refuses on `kill_switch_active` / `kill_switch_unreadable` / `settings_mode_downgraded` / `settings_unreadable` / `cycle_mode_unknown`; reports `soft_halt_active` | `execution/agentic_cycle.py` |
| 6 | Scout and Analyst validated against the live queue, not the cycle's snapshot | `validate --queue "$QUEUE"`; skill's cycle overrides made explicit | `.claude/agents/rh-research-scout.md`, `rh-strategy-analyst.md`, skill (and its `.agents/` port) |
| 7 | The thesis validator accepted agent-written files as cite sources | `assemble` records each file in `inputs/.assembled.json`; `verify_assembled` re-derives it from the raw captures; in a cycle run a `file:` cite must verify (else the thesis is invalid → "thesis unavailable"); attended runs list `unverified_cite_files`; dotfiles are never cite sources | `execution/agentic_inputs.py`, `execution/agentic_research.py` |
| 8 | The app's MCP tools return markdown with an embedded ```json block that assemble couldn't extract | `extract_payload` accepts exactly one fenced json block (also inside `structuredContent.result`) | `execution/agentic_inputs.py` |
| 9 | `get_regime_status` payload had no as-of | `snapshot_timestamp`, `snapshot_age_minutes`, `snapshot_stale` (180-min constant), markdown age line; `get_recommendation` gains `evaluated_at` | `investyo_mcp_server.py` |
| 10 | `fail_cycle` demoted completed cycles and pushed a false alert | Only transitions a running or missing cycle; `finish` on a completed one exits 2 without demoting | `execution/agentic_cycle.py` |
| 11 | A same-day `pending` approval blocked cycles all day | Counts as handled for 60 min (`PENDING_HANDLED_MAX_AGE_MINUTES`); the preflight's live pending check still dedups | `execution/agentic_cycle.py` |
| 12 | The capture hook started Python on every Robinhood/investyo MCP call | Shell fast path over a keyed, gitignored cache of the resolved agentic dir; any doubt runs Python | `.claude/hooks/capture_agentic_mcp.sh`, `execution/agentic_inputs.py` |
| 13 | `write_preflight` used a fixed temp name | `mkstemp` + `os.replace`, 0o644, cleanup on failure | `execution/agentic_preflight.py` |
| 14 | The scout pass/fail was an LLM parsing error strings | `research_required_ok`, `research_errors_by_symbol`, `research_doc_errors`, `required_symbols`; the command reads the boolean | `execution/agentic_research.py`, `.claude/commands/rh-agentic-cycle.md` |
| 15 | Day P&L computed twice | `_daily_pnl_detail` single pass; public outputs unchanged | `execution/agentic_preflight.py` |

## Integration notes
- `tests/test_agentic_cycle.py::TestSummaryForRun` hand-wrote its cite file; it now
  goes through the real `capture_event` → `assemble` path (the new rule correctly
  rejected the hand-written file).
- `execution/agentic_order_guard.py` added to `_EXECUTION_ZONE_GUARDED_FILES`
  (`tests/test_pipeline_smoke.py`); the settings census artifact regenerated for
  the new module.
- The regime-check golden test pops the two always-present new `limits` keys
  (`soft_halt_active`, `ledger_readable`), asserts their defaults, and compares the
  rest to the unchanged golden.

## Disclosed limits
- The guard allows everything when no cycle is running (attended placements keep
  the skill's in-chat / phone confirmation), and while a cycle runs it also holds an
  attended session in another window to that cycle's verdicts.
- `agent_type` is checked only when Claude Code sends it; the coordinator and the
  Trader are otherwise indistinguishable, but either can only place an exact
  preflight-passed order.
- The guard does not verify `account_number` is the Agentic account.
- `verify_assembled` proves a file came through `assemble` from `inputs/raw/`; an
  agent that can write both raw captures and the manifest could still forge both.
- The guard's market-hours check may call FMP; a stall past the hook's 10 s limit
  denies (fail closed).
- Antigravity has no equivalent PreToolUse interception (unchanged gap).

## Verification
See the PR body for the `make local-ci` table and the targeted run.
