# Agentic burn-in rehearsal mode: walkthrough

Plan: `.claude/agentic_burnin_rehearsal_implementation_plan.md`. Tracker: `.claude/agentic_burnin_rehearsal_task.md`.

## Why
The burn-in (`execution/agentic_review.py::burnin_status`) counts days with a completed `review` cycle.
Since 2026-11-13 every market-hours gate check returned `all_intents_gate_blocked` with
`{"hmm_regime": N}`: the daemon's `PreTradeRiskGate.hmm_regime_check` blocks every queued BUY while the HMM
reads risk-off. The operator chose to rehearse those cycles (review mode only) instead of loosening the gate,
which would also change the paper-pipeline trades the feature freeze counts.

## What happens in a rehearsal
1. **Gate** (`agentic_cycle.gate`). In the all-gate-blocked branch, `_rehearsal_eligible` requires settings
   mode `review`, queue mode `review`, and every intent `agentic_preflight.rehearsal_waivable` (its
   `gate_reasons` check names, minus `notional_cap_unset`, are non-empty and within `{"hmm_regime"}`).
   Then, unless this queue already has a cycle (reported `already_handled` as before), the day's count from
   `rehearsals_today()` decides: one completed → `rehearsal_done_today`; two started →
   `rehearsal_attempts_exhausted`; unreadable → the plain `all_intents_gate_blocked` (fail closed).
   Otherwise the result is `run: true, rehearsal: true, mode: review` and the later checks (another cycle
   running, all handled, dry run) still apply.
2. **begin / start_cycle** write `"rehearsal": true` into `cycle.json` (only with mode `review`).
3. **Preflight** (`agentic_preflight.main`) reads `<--queue>.parent/cycle.json`; it is a rehearsal only if
   that file says `rehearsal: true`, `mode: review` and has this queue's `generated_at`. `preflight(...,
   rehearsal=True)` (ignored unless the queue is `review`) moves `GATE_BLOCKED` and the intent's `REGIME_*`
   reasons into `rehearsal_waived`. Every other check still vetoes and sizing (cumulative buying power,
   gross cap, sector) runs as normal, so the preview uses real sizes. Then
   `passed = not blockers and not reasons and not rehearsal_waived` (never true for a rehearsed intent),
   `placeable = passed and mode == "live"`, and `rehearsal_selected = rehearse and not blockers and not
   reasons and rehearsal_waived`. Only a rehearsal report carries the new keys (`rehearsal`,
   `n_rehearsal_selected`, per-verdict `rehearsal_waived` / `rehearsal_selected`); a normal preflight.json
   keeps its exact shape (the regime-check golden test still passes unchanged).
4. **passed / research / summary** all go through `agentic_preflight.covered_verdicts`: passed verdicts, or
   rehearsal-selected ones when the preflight says `rehearsal: true`. `preflight_passed` adds
   `rehearsal: true` and covers nothing if `cycle.json` and `preflight.json` disagree. `n_passed` keeps
   meaning "intents to cover", so `finish --nothing-passed` works unchanged. The push reads
   "Rehearsal: N previewed (blocked by the regime gate), M vetoed", each line "Previewed (rehearsal, not
   placed) ...".
5. **Trader** previews only (command, skill, agent docs). The order guard is untouched: it denies any
   placement in a non-`live` cycle (`cycle_mode_not_live`) and any verdict that is not `passed`
   (`ref_id_not_a_passed_verdict`), so a rehearsal order is denied twice over.
6. **Review**: rehearsal cycles count as review days (operator). `cycle_health` adds `rehearsal_days`
   (review days whose every completed review cycle was a rehearsal) and `n_rehearsed`; `n_would_pass` and
   the outcomes still use `passed` only. `burnin_status` adds `rehearsal_days` and a `disclosures` note
   (never a blocker); the push title reads "Burn-in day N/10 (K rehearsal)". A placed rehearsal order trips
   `placed_in_review_cycle` and `placed_vetoed_or_oversized`.

## Defaults
No new setting. Rehearsals are on by default (features-ship-on policy) and limited to `review` mode, so no
real money can move. Paper trading and `PreTradeRiskGate` are unchanged.

## Verification (this branch)
- `tests/test_agentic_burnin_rehearsal.py`: 51 passed.
- `tests/test_agentic_*.py` + `tests/test_rh_agent_tool_allowlists.py` + `tests/test_agent_docs_sync.py` +
  `tests/test_pipeline_smoke.py` + `tests/test_measure_settings_census.py` + `tests/test_settings_liveness.py`
  (`-m "not network and not slow" -n auto`): all passed (counts in the PR).
- Mutation check: with `passed` computed as `not blockers and not reasons` (ignoring the waived list),
  6 tests fail, including the order-guard test (`verdict_not_placeable` instead of
  `ref_id_not_a_passed_verdict`) and both review tests (the placed rehearsal order is no longer flagged;
  `n_would_pass` becomes 1). Reverted.
- Settings census / liveness artifacts regenerated (line shifts in `agentic_preflight.py` only).

## Post-merge checks (on the Mac)
`python -m execution.agentic_cycle gate` in market hours shows `run: true, rehearsal: true`; the first
cycle's `cycle.json` has `rehearsal: true`; every verdict in its `preflight.json` has `passed: false` and the
rehearsed ones `rehearsal_selected: true`; the placed ledger gets no new rows; the 16:40 review shows
`review_days: 1` and `rehearsal_days: 1`.

## Known follow-up
The webapp burn-in widgets (`shared/agentic_approvals.py` passes through `review_days`, `unmet`,
`safety_failures`) do not show `rehearsal_days` / `disclosures` yet.
