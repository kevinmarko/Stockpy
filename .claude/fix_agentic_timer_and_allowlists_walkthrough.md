# Walkthrough: agentic cycle timer, staleness budget, gate-blocked skip, agent allowlists

Branch `fix-agentic-timer-and-allowlists`. Plan:
`.claude/fix_agentic_timer_and_allowlists_implementation_plan.md`. Operator-approved in chat
(2026-11-16). Bug fix / cleanup; no new settings flag, no new capability.

## Why

From the operator's `output/agentic_cycle.out` (283 gate lines): 260 `market_closed`, 13
`no_actionable_intents`, 10 `queue_stale`. The daemon's queues on 2026-11-16 were written at
14:32:55, 15:32:55, 16:33:48 and 17:34:02 UTC (hourly, under a minute of drift), but the cycle
treated a queue as stale after 30 min (20 with headroom), so about half the in-session ticks
skipped. And the live queue's three BUYs are all `gate_allowed: false`
(`hmm_regime: HMM risk-off=1.000 > block threshold 0.80`), which the gate reported only as
`no_actionable_intents`.

## What changed

### Fix 3a: timer only in weekday market hours

- `scripts/com.investyo.rh-agentic-cycle.plist`: `StartInterval 900` replaced by
  `StartCalendarInterval`, Monday–Friday at 09:30, 09:45 … 15:30 (25 ticks a day, 125
  entries). launchd uses the Mac's local clock; the plist comment states the US Eastern
  assumption. 15:45 and 16:00 are left out because the gate's `CLOSE_BUFFER_MINUTES` (20)
  skips every start within 20 min of the close, so those ticks could only log a skip.
- The code gate stays the authority (holiday-aware `is_us_market_open_now` + regular-session
  clock), so a holiday tick or a Mac in another zone still skips safely.
- `scripts/agentic_timers.py`: `cycle_times()` / `cycle_schedule()` produce the entries (the
  test compares the template against it), `local_tz_matches_schedule()` compares the Mac's UTC
  offset with `America/New_York`, and `assess(..., local_tz_matches_et=)` reports a Mac not on
  Eastern time as a problem (unknown → a note). `check` and the installer print it.
- `scripts/install_agentic_timers.command`: header only (hours, ET, re-run after a template
  change) and the `--help` line range. `render_plist` already copies `StartCalendarInterval`
  through unchanged (pinned by `test_schedule_and_launcher_unchanged` and the new
  `test_rendered_cycle_plist_keeps_the_calendar`).
- **Not done here, on purpose:** the live launchd job was not installed, unloaded or reloaded.
  **The operator re-runs `./scripts/install_agentic_timers.command`** (it unloads the old copy
  and loads the new one). Until then the installed copy keeps firing every 15 min, 24/7, with
  the new code's gate deciding each tick.

### Fix 3b: staleness budget = 75 min (gate and preflight share it)

- `execution/agentic_preflight.py::DEFAULT_STALE_AFTER_MINUTES` 30 → **75**.
  `execution/agentic_cycle.gate` already imports this constant, so they cannot diverge: the
  gate starts a cycle only while the queue is ≤ 75 − 10 (`QUEUE_STALE_HEADROOM_MINUTES`) =
  **65 min** old, and the preflight (which runs first in the cycle) vetoes `queue_stale` only
  past 75. So the cycle never starts a run the preflight would veto for age.
- Why 75: 60 (hourly cadence) + 5 (a slow daemon cycle; observed drift < 1 min/h) + 10
  (headroom for the risk stage to reach the preflight). With 70 a queue written a minute late
  (61 min old at the next tick) would already skip as `queue_near_stale`.
- Default-value policy: this is a code constant, not a `settings` default, and it is a timing
  tolerance. It changes when a cycle may run, not what the pipeline decides or sizes. A
  45-minute-old queue is the current signal (no newer one exists until the next hourly
  cycle). Price freshness is untouched: quotes ≤ 15 min, inputs ≤ 10 min, BUY ask ≤ 3% above
  the queue's `decision_price`, spread ≤ 50 bps, all still vetoes.
- The Trader follows the `robinhood-execution` skill, whose ~30-minute hard stop would have
  refused a queue the preflight passed. Both skill copies (`.claude/` and `.agents/`) now say:
  in the unattended cycle the preflight's `queue_stale` run blocker replaces that rule and the
  Trader does not re-measure queue age (any run blocker → place nothing). The attended
  `/rh-execute` path keeps ~30 minutes (stricter; it can refresh the queue).
- Disclosed, unchanged: `shared/robinhood_execution_panel.py::STALE_QUEUE_SECONDS` (the webapp's
  stale badge) and `scripts/preflight_check.py` keep the attended ~30-minute rule, so the
  webapp may show a 40-minute queue as stale while the unattended cycle still uses it.

### Fix 3c: `all_intents_gate_blocked`

- New `SKIP_ALL_GATE_BLOCKED = "all_intents_gate_blocked"`: the queue has intents and none has
  `gate_allowed: true`. `GateResult.gate_blocked_checks` (via `count_gate_blocked_checks`)
  counts gate-blocked intents per check: the text before the first `:` of each `gate_reasons`
  entry, once per intent; a reason with no colon (`notional_cap_unset`) is its own name; a
  blocked intent with no readable reason counts as `unspecified`.
- Audit follow-up: a live queue whose intents passed the gate but none is `allow_place`
  skips as `no_placeable_intents`, with `not_placeable_reasons` (`count_not_placeable_reasons`;
  e.g. `{"notional_cap_unset": 2}`) plus `gate_blocked_checks` for any gate-blocked ones.
  `no_actionable_intents` now means only a queue with no intents.
- Replay of the live queue file through the pure gate (read-only):
  `{"run": false, "reason": "all_intents_gate_blocked", "run_id": "20261116T173402Z", "mode": "review", "n_actionable": 0, "gate_blocked_checks": {"hmm_regime": 3}}`;
  at 66 min `queue_near_stale`, at 76 min `queue_stale`.
- Consumers: only the launcher's printed JSON line and the coordinator's `begin` carry gate
  reasons. `execution/agentic_review.py`, `shared/agentic_approvals.py` and the Pilots
  agentic endpoints don't read them (grep). The coordinator command's skip list mentions the
  new case.

### Fix 4: agent tool allowlists

- `rh-strategy-analyst`: `get_signal_breakdown` removed (it reads a `DailySignals` table nothing
  writes); the prose now says the queue's `context.score_components` is the per-module record,
  and reuses the Risk Manager's `inputs/regime.json` when present. Added the third investyo
  spelling `mcp__claude_ai_investyo__` for its two tools: that is how the headless `claude -p`
  CLI names the claude.ai investyo connector (seen in this Mac's Claude Code session logs),
  the same class of bug as `claude_ai_Robinhood` on 2026-11-13.
- `rh-research-scout`: `news` removed from the `research.json` schema, the procedure and the
  description, with a stated permanent gap (no granted tool returns news).
  `agentic_research._research_entry_errors` rejects a non-empty `news` value; `[]`/absent
  still validates (older files). `get_equity_fundamentals` and `get_earnings_results` removed
  under all three Robinhood prefixes (the procedure never used them).
- `rh-risk-manager` and `rh-trader`: `get_regime_status` under `mcp__investyo__`,
  `mcp__investyo-platform__` and `mcp__claude_ai_investyo__`, read-only, with one sentence each:
  save it to the run's `inputs/` as context (`regime.json` for risk, `regime_trader.json` for
  the trader so it never overwrites the risk manager's file). `agentic_preflight.py`'s check
  logic is untouched; another agent builds the preflight regime check.
- `execution/agentic_cycle.allowed_tools()` parses the frontmatter, so the launcher's
  `--allowedTools` union follows automatically (`TestAllowedTools` passes; no order tool
  outside the Trader).

## Verification (run this session)

```
$ NO_VENV_REEXEC=1 /Users/kevinlee/Stockpy-live/.venv/bin/python -m pytest tests/test_agentic_cycle.py tests/test_rh_agent_tool_allowlists.py tests/test_agentic_timer_installer.py tests/test_agentic_research.py tests/test_agentic_preflight.py tests/test_pilots_agentic.py tests/test_agentic_review.py -q
811 passed, 2 skipped in 7.31s
$ NO_VENV_REEXEC=1 /Users/kevinlee/Stockpy-live/.venv/bin/python -m ruff check . --select=F821,F822,F823,E9
All checks passed!
$ ... -m pytest tests/test_robinhood_e2e.py tests/test_pipeline_smoke.py tests/test_agentic_approvals.py tests/test_agentic_inputs.py tests/test_execution_queue_gating.py tests/test_agent_docs_sync.py -q
132 passed in 6.66s
$ bash -n scripts/install_agentic_timers.command && plutil -lint scripts/com.investyo.rh-agentic-cycle.plist
scripts/com.investyo.rh-agentic-cycle.plist: OK
```

Not run (per the task): `make ci` / `make local-ci`. No `.venv` in the worktree, so the main
checkout's interpreter was used with `NO_VENV_REEXEC=1`.

## Not verified

- The new schedule has not fired under launchd (not installed here). The plist parses, lints
  and equals `cycle_schedule()`; the first real check is the next weekday 09:30 after the
  operator re-runs the installer.
- The `mcp__claude_ai_investyo__` prefix is inferred from this Mac's Claude Code session logs
  (`claude_ai_investyo__<tool>` names), not from a headless run of this cycle.
- No agent session was run with the new allowlists.

## Docs updated

`docs/RUNBOOK.md` (timer hours, re-run the installer, queue age and the 75-min budget, skip
reasons incl. `queue_near_stale`, `near_market_close`, `all_intents_handled`,
`all_intents_gate_blocked`), `docs/architecture/execution.md`,
`docs/architecture/webapp-and-gui.md`, `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md`, the
coordinator command and both `robinhood-execution` skill copies.

## Index edits needed in files this task could not touch

- `docs/architecture/testing.md`: the `tests/test_agentic_timer_installer.py` entry could add
  "the cycle plist's `StartCalendarInterval` equals `cycle_schedule()` and ends before the
  gate's close buffer; Mac-timezone check"; the `tests/test_agentic_cycle.py` entry could add
  "`all_intents_gate_blocked` + per-check counts; one 75-min stale budget shared with the
  preflight"; `tests/test_rh_agent_tool_allowlists.py`: "investyo tools identical under
  `investyo` / `investyo-platform` / `claude_ai_investyo`; risk + trader hold only
  `get_regime_status` from investyo; no `get_signal_breakdown` anywhere".
- `CLAUDE.md` / `AGENTS.md`: no rule changed. Optionally, the Robinhood paragraph's
  "optional launchd timer" could say "weekdays 09:30–15:30 ET".

## Out-of-scope findings

- The `agentic-discovery` skill calls the investyo `get_signal_breakdown`, which the
  Scout (who runs discovery) was never granted, and which reads the same unwritten table.
  Attended-only; worth its own fix.
- The Scout still holds `get_equity_quotes` and `get_accounts`, which its research procedure
  does not use (discovery may); left as is because the task named only the two removed tools.
- RUNBOOK's heading "Agentic cycle (unattended): Scout → Analyst → Risk → Trader" predates the
  2026-11-14 reorder (Risk first); not changed here.

## Audit follow-ups (additive commit)

1. New skip `no_placeable_intents` + `GateResult.not_placeable_reasons` (live, gate-passed,
   not `allow_place`, e.g. `notional_cap_unset`); `no_actionable_intents` = empty queue only.
2. `agentic-discovery` skill (both copies): cross-reference with `get_recommendation`
   (and a queued intent's `context`), not the dead `get_signal_breakdown`.
3. `scripts/preflight_check.py::check_robinhood_queue_fresh` defaults to
   `agentic_preflight.DEFAULT_STALE_AFTER_MINUTES` (75). `tests/test_robinhood_e2e.py`'s
   attended-skill driver keeps 30 as a named `ATTENDED_STALE_AFTER_MINUTES`, pinned as
   stricter than the shared budget and against both skill copies.
4. `agentic_preflight.py` comment: the drift veto is BUY-only and one-sided (ask ran up
   more than `MAX_DRIFT_PCT` above `decision_price`); no veto logic changed.
5. `tests/test_rh_agent_tool_allowlists.py::test_rh_trader_allowlist_is_exactly_pinned`.
