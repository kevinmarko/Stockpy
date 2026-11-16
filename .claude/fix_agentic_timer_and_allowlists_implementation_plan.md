# Fix 3 + Fix 4: agentic cycle timer, staleness budget, gate-blocked skip, agent tool allowlists

Branch: `fix-agentic-timer-and-allowlists`. Operator-approved in chat (2026-11-16). Bug-fix /
cleanup work, allowed under the feature freeze (no new settings flag, no new capability).

## Evidence (live, read-only)

`output/agentic_cycle.out` on the operator's Mac: 283 gate lines, 260 `market_closed`, 13
`no_actionable_intents`, 10 `queue_stale`. Queue `generated_at` values on 2026-11-16:
14:32:55, 15:32:55, 16:33:48, 17:34:02 UTC, i.e. the daemon rewrites the queue every
60 min + under a minute of drift. The current queue has three BUYs, each
`gate_allowed: false` with `hmm_regime: HMM risk-off=1.000 > block threshold 0.80`, and the
gate reports that as `no_actionable_intents`.

## Fix 3

### (a) Timer only in market hours

- `scripts/com.investyo.rh-agentic-cycle.plist`: replace `StartInterval 900` with
  `StartCalendarInterval`, Monday–Friday, every 15 min from 09:30 to 15:30 local time
  (25 ticks a day, 125 entries). launchd uses the Mac's local clock; the operator's Mac is on
  US Eastern time (stated in the plist comment). 15:45 and 16:00 are left out on purpose: the
  gate's `CLOSE_BUFFER_MINUTES` (20) skips every start within 20 min of the 16:00 close, so
  those ticks could only ever log `near_market_close` / `market_closed`.
- The code gate stays the authority: holiday-aware `is_us_market_open_now` plus the
  regular-session clock. A holiday tick, or a Mac on another timezone, still skips there.
- `scripts/agentic_timers.py`: a pure `cycle_schedule()` that returns the expected entries
  (single source the test compares the template against) and an `ET` timezone check in
  `check` (`assess(..., local_tz_matches_et=...)`): a Mac whose clock is not on Eastern time
  gets a problem line, because the window would shift.
- `scripts/install_agentic_timers.command`: header comment only (it renders the template
  through `render_plist`, which already preserves `StartCalendarInterval`).
- Not done: no live `launchctl` load/unload. The operator re-runs
  `./scripts/install_agentic_timers.command` to pick it up (RUNBOOK + walkthrough say so).

### (b) Staleness budget

- One constant: `execution/agentic_preflight.py::DEFAULT_STALE_AFTER_MINUTES` 30 → **75**.
  `agentic_cycle.gate` already imports it, so gate and preflight move together and stay
  consistent: the gate starts a cycle only while the queue is at most 75 − 10 (headroom) =
  65 min old, so the preflight (which runs first in the cycle, minutes later) never vetoes
  a run the gate started as `queue_stale`.
- Why 75: the daemon writes hourly (60 min) with observed drift under 1 min; 5 min of slack
  for a slow daemon cycle; 10 min of headroom (unchanged) for the risk stage to reach the
  preflight. A queue that is 45 minutes old is the current signal, not an old one: no newer
  one exists until the next hourly cycle.
- Price freshness is not loosened: per-intent quotes must still be ≤ 15 min old, inputs
  ≤ 10 min, BUY ask ≤ 3% above the queue's `decision_price`, spread ≤ 50 bps. Those vetoes,
  not the queue age, protect against trading on moved prices.
- Default-value policy: this is a code constant (not a `settings` field) and a timing
  tolerance. It changes when a cycle may run, not what the pipeline decides or sizes, and
  every price check above still applies. Stated in the walkthrough.
- `robinhood-execution` skill (`.claude/` and `.agents/` copies): the Trader stage
  follows that skill, whose ~30-minute hard stop would refuse a queue the preflight passed.
  Add an Unattended-cycle override: the preflight's `queue_stale` run blocker replaces the
  ~30-minute rule and the Trader does not re-measure queue age. The attended `/rh-execute`
  path keeps ~30 minutes (stricter; it can refresh the queue). Pinned by
  `tests/test_agentic_cycle.py::test_skill_unattended_rules_pinned`.
- Disclosed, unchanged: `shared/robinhood_execution_panel.py::STALE_QUEUE_SECONDS` (webapp
  badge) and `scripts/preflight_check.py` keep the attended ~30-minute rule.

### (c) `all_intents_gate_blocked`

- New `SKIP_ALL_GATE_BLOCKED = "all_intents_gate_blocked"` when the queue has intents and
  none has `gate_allowed: true`. `GateResult` gains `gate_blocked_checks`
  (`{"hmm_regime": 3}`): per intent, each distinct check name (text before the first `:`
  in `gate_reasons`; no reasons → `unspecified`), counted over the gate-blocked intents.
  Also filled on `no_actionable_intents` when some intents are gate-blocked.
- `no_actionable_intents` stays for an empty queue and for live queues where intents pass
  the gate but are not `allow_place`.
- Consumers: only the printed JSON line (`.out`) and the coordinator's `begin` read gate
  reasons; `agentic_review.py`, `shared/agentic_approvals.py` and the Pilots endpoints do not
  (grep confirmed). RUNBOOK's skip-reason list is updated.

## Fix 4: agent tool allowlists

- `rh-strategy-analyst`: drop `get_signal_breakdown` (it reads the `DailySignals` table
  nothing writes). Add the third investyo spelling `mcp__claude_ai_investyo__` (how the
  headless `claude -p` names the claude.ai investyo connector, seen in this machine's session
  logs) for its two remaining tools, the same class of fix as `claude_ai_Robinhood`. Prose:
  reuse the Risk Manager's `regime.json` when it exists.
- `rh-research-scout`: remove `news` from the `research.json` schema and procedure (no
  granted tool returns news) and from the description. The validator rejects a non-empty
  `news` list (an unsourced field would otherwise be presented as research); an empty list
  from older files still validates. Remove `get_equity_fundamentals` and `get_earnings_results`
  under all three Robinhood prefixes (the procedure never uses them).
- `rh-risk-manager` and `rh-trader`: grant `get_regime_status` under `mcp__investyo__`,
  `mcp__investyo-platform__`, `mcp__claude_ai_investyo__` (read-only), plus one sentence: save
  it to the run's `inputs/` as context. No change to `agentic_preflight.py`'s check logic.
- `execution/agentic_cycle.py::allowed_tools` parses the frontmatter, so the union follows
  automatically; `tests/test_agentic_cycle.py::TestAllowedTools` pins that.
- `tests/test_rh_agent_tool_allowlists.py`: update the exact sets, pin that every investyo
  tool is listed under all three spellings, and that the risk manager / trader hold exactly
  `get_regime_status` from investyo.

## Tests

`tests/test_agentic_cycle.py` (stale/near-stale ages from the constants, new skip, counts,
plist calendar), `tests/test_agentic_preflight.py` (31-min literal → constant),
`tests/test_agentic_timer_installer.py` (template == `cycle_schedule()`, no
`StartInterval`, last tick before the close buffer, ET check), `tests/test_agentic_research.py`
(news rejected / empty accepted), `tests/test_rh_agent_tool_allowlists.py`.

## Documentation step

- `docs/RUNBOOK.md`: timer hours, the reinstall step, the 75-minute budget, the skip-reason
  list (adds `queue_near_stale`, `near_market_close`, `all_intents_handled`,
  `all_intents_gate_blocked`).
- `docs/architecture/execution.md`: `agentic_cycle.py` / `agentic_preflight.py` entries.
- `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md`: capability changes (investyo regime read for
  the risk manager and trader; analyst loses `get_signal_breakdown`; scout loses two reads
  and the news field; "the Scout reads untrusted news" limit corrected).
- Not edited (forbidden in this task): `CLAUDE.md`/`AGENTS.md` (the "every 15 min" Robinhood
  paragraph does not name the hours; no rule changed), `docs/architecture/testing.md`.
  Listed in the walkthrough.
