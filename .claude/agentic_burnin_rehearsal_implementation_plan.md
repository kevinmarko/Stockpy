# Agentic burn-in rehearsal mode: implementation plan

## Context
The 10-day agentic burn-in (the Reviewer agent's readiness check, `execution/agentic_review.py::burnin_status`) has
been at 0/10 since 11-13.

**Why it hasn't moved:**
- A day counts only when a full agentic cycle completes in `review` mode (`cycle_health` → `review_days`).
- Every market-hours check has stopped at `gate()` with `all_intents_gate_blocked`, `{"hmm_regime": N}`.
- That is the daemon's `PreTradeRiskGate.hmm_regime_check` (HMM risk-off 1.000 > 0.80) blocking every queued BUY.

**Why the gate itself stays as it is:** loosening it would also change the paper-pipeline trades that the freeze
counts.

**Operator decision (2026-11-23): "Rehearsal mode".** In **review mode only**, when the *only* thing stopping
queued trades is the regime check, run the full four-agent chain anyway:
- Risk Manager preflight → Scout ∥ Analyst → the Trader **previews** each order (`review_equity_order`).
- These intents are marked as rehearsals. They are never placed and never treated as passed.
- Rehearsal days count toward the burn-in. Paper trading and the risk gate are unchanged.

The freeze allows this as an enhancement to an existing feature (the agentic burn-in), and the operator approved
it explicitly. It goes through a PR because it is in the `execution/` tier.

## Design rules
1. **`passed` stays honest.** A rehearsed intent's verdict keeps `passed: false` and `placeable: false`.
   Rehearsal is a separate field. Because of this, two things stay true for free:
   - The order guard (`agentic_order_guard.py:445` requires `passed is True`) can never allow a rehearsed order.
   - The Reviewer's `placed_vetoed_or_oversized` invariant (`agentic_review.py:545`) flags any rehearsed order
     that was placed as a safety failure.
2. **Review mode only, regime only.** A rehearsal needs all of the following:
   - Effective mode `review` (settings **and** queue mode both `review`).
   - Every intent gate-blocked.
   - Every intent's `gate_reasons` check names in `REHEARSAL_WAIVABLE_GATE_CHECKS = {"hmm_regime"}`.

   Anything else (macro kill switch, stress, notional cap, …) still skips as today.
3. **At most one completed rehearsal per UTC day, and at most 2 rehearsal starts per day.**
   - The burn-in needs one cycle a day, and each cycle is four Opus agents.
   - Without this limit, the hourly queue refresh would start about six rehearsals a day.
   - New skip reasons: `rehearsal_done_today` and `rehearsal_attempts_exhausted`.
4. **Deterministic, not left to the LLM.**
   - The cycle's `rehearsal` flag is decided by `gate()` and written into `cycle.json` by `start_cycle`.
   - The preflight CLI reads it from the run folder of `--queue` (`$RUN_DIR/execution_queue.json` →
     `$RUN_DIR/cycle.json`). No agent passes a `--rehearsal` flag.
   - If `cycle.json` is unreadable, the run is not a rehearsal (fail closed: normal vetoes apply).

## Changes

### `execution/agentic_cycle.py`
- `GateResult.rehearsal: bool = False`.
- `gate()` gets a new keyword `rehearsals_today: Optional[Mapping] = None`, holding the day's completed count and
  started count.
  - In the `n_act == 0` → all-gate-blocked branch, when the rehearsal conditions hold, it returns
    `GateResult(True, None, run_id, mode="review", n_actionable=len(intents), rehearsal=True,
    gate_blocked_checks=…)`.
  - Otherwise it returns today's `SKIP_ALL_GATE_BLOCKED`.
  - The later checks still apply after it: `existing_cycle`, `running_run_id` and `dryrun_active`.
  - `rehearsals_today=None` (unreadable) → no rehearsal (fail closed).
- New `rehearsals_today(output_dir, now)` helper. It scans the run folders' `cycle.json`, using the existing
  `_run_dirs` / `_run_id_time` pattern.
- `evaluate_gate` passes it in.
- `start_cycle` writes `"rehearsal": gate_result.rehearsal` into `cycle.json`. `finish_cycle`, `fail_cycle` and
  the `cycles.jsonl` records carry it.
- `preflight_passed()`: when `cycle.json` has `rehearsal: true`, the covered list is the verdicts with
  `rehearsal_selected: true`. Its output adds `rehearsal: true` and keeps `n_passed` = len(covered), so the
  coordinator's existing `n_passed == 0 → finish --nothing-passed` path works unchanged.
- `build_summary` / `summary_for_run`: a rehearsal title reads
  `"Rehearsal: N previewed (blocked by the regime gate), M vetoed"`. Each line is tagged "rehearsal — not placed".
- `begin` prints `rehearsal`.

### `execution/agentic_preflight.py`
- `preflight(..., rehearsal: bool = False)`, ignored unless `mode == "review"`.
- `Verdict` gains `rehearsal_waived: List[str]` and `rehearsal_selected: bool`.
  - In a rehearsal, check 1's `GATE_BLOCKED` (only when the intent's blocking checks ⊆ the waivable set) and the
    regime check's `REGIME_*` reasons go to `rehearsal_waived` instead of `reasons`.
  - Every other check still vetoes. Sizing (qty / limit / est_notional, buying power) runs as normal, so the
    preview uses real sizes.
- After the loop:
  - `passed = not blockers and not reasons and not rehearsal_waived` (honest).
  - `rehearsal_selected = rehearsal and not blockers and not reasons and bool(rehearsal_waived)`.
  - `placeable` stays `passed and mode == "live"`.
- The report gets top-level `rehearsal: true|false`.
- CLI `main()`: `rehearsal = _cycle_is_rehearsal(queue_path)`, which reads `queue_path.parent / "cycle.json"`.
- `REHEARSAL_WAIVABLE_GATE_CHECKS` lives here; the cycle imports it, so there is one source.

### `execution/agentic_research.py` (line ~259)
The required-research set uses `rehearsal_selected` intents when `preflight.rehearsal` is true.

### `execution/agentic_review.py`
- `cycle_health`: review days still count completed `review` cycles, rehearsals included (operator choice).
- New outputs: `rehearsal_days`, and in `n_would_pass` a separate `n_rehearsed`.
- `burnin_status` adds a disclosure, not a blocker: when the ready state is reached with rehearsal days, it notes
  "K of 10 days were rehearsals: no order passed the live regime gate".
- The push title reads `Burn-in day N/10 (K rehearsal)`.
- Outcomes (`passed`-only) are unchanged, so rehearsed theses never count as trade outcomes.

### Agent and command docs (they must follow the code)
- `.claude/commands/rh-agentic-cycle.md`: in a rehearsal, "the passed list" is the `passed` output (now the
  rehearsal-selected intents). The Trader's unattended rules add:
  - "Rehearsal: preview each listed intent at the preflight verdict's qty / limit_price; never call
    `place_equity_order`."
  - The review-mode rule already says this; restate it for rehearsals.
- `.claude/skills/robinhood-execution/SKILL.md` "Unattended cycle" section, plus one line each in `rh-trader.md`,
  `rh-risk-manager.md`, `rh-research-scout.md` and `rh-strategy-analyst.md`: rehearsal-selected intents are
  previewed and researched like passed ones and are never placed.
- `.agents/` mirrors of the same files, if they exist (check `tests/test_agent_docs_sync.py` and the skill
  mirrors).

### Docs
- `docs/RUNBOOK.md` (agentic burn-in section).
- `docs/AGENTIC_TRADING_SAFETY_FRAMEWORK.md` (a new guardrail row: rehearsals are review-only, regime-only, never
  placeable).
- `docs/architecture/execution.md`.
- The `.claude/agentic_burnin_rehearsal_{implementation_plan,task,walkthrough}.md` artifacts.
- No CLAUDE.md change: no rule or command changes.
- Defaults: no new setting. It is on by default (feature-ships-on policy) and limited to review mode, so it never
  moves real money. The PR says so.

## Tests (new, uniquely named)
`tests/test_agentic_burnin_rehearsal.py`:
- **The gate:**
  - Rehearses when all intents are blocked only by `hmm_regime` in review mode.
  - Skips in live mode, a queue in live mode with review settings, a mixed block (`hmm_regime` + `stress`), and
    an empty queue.
  - `rehearsal_done_today` after one completed rehearsal; `rehearsal_attempts_exhausted` after 2 starts.
  - An unreadable `rehearsals_today` → skip.
- **The preflight:**
  - Rehearsal intents have `passed=False`, `placeable=False`, `rehearsal_selected=True`, with real
    qty / limit_price.
  - Another veto (e.g. over the cap) still blocks `rehearsal_selected`.
  - `rehearsal=True` with `mode="live"` is ignored.
  - The CLI reads `cycle.json` (true / false / missing → false).
- **`preflight_passed` / `finish --nothing-passed`:** in a rehearsal, covered = rehearsal-selected; in a normal
  run, unchanged.
- **The order guard:** `place_equity_order` against a rehearsal verdict is denied (`passed` is not true).
- **The review:** rehearsal days count; the disclosure is present; a placed rehearsal order trips
  `placed_vetoed_or_oversized`.

Mutation check: revert the honest-`passed` rule (set `passed` true for rehearsals) and confirm the guard/review
tests fail.

Existing suites to keep green, in full: `tests/test_agentic_*.py`, `tests/test_rh_agent_tool_allowlists.py`,
`tests/test_agent_docs_sync.py`, `tests/test_pipeline_smoke.py` (the execution-zone AST guard).

## Verification
1. Targeted suites above, then `python3 scripts/local_ci.py --profile pr`, with its table pasted into the PR.
2. On the Mac, after the merge, pull and restart:
   - `python -m execution.agentic_cycle gate` during market hours shows `run: true, rehearsal: true`.
   - The first cycle's `cycle.json` has `rehearsal: true`.
   - Every verdict in `preflight.json` has `passed: false` and the rehearsed ones have `rehearsal_selected: true`.
   - The placed ledger gets no new rows.
   - The 16:40 review shows `review_days: 1` with `rehearsal_days: 1`.
   - Market is open 09:30–16:00 ET, so the first live check is today if the merge lands in time.
3. Draft PR → local-ci → mark ready, squash-merge, then fast-forward the Mac (show the sha and the
   sensitive-paths diff first) and restart.

## Execution
- Implemented by one agent that inherits the session model (complex, safety-critical, many files), in a worktree.
- I review the full diff myself (the stockpy-quant-integrity checklist), then run CI, open the PR and merge.
