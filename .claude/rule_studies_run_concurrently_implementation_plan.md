# Rule studies run concurrently: implementation plan

Operator decision 2026-11-30: start the queued shadow-ledger studies S4, S6 and S5 now, alongside S2 and S3,
instead of waiting for slots. S5 no longer waits for S2. The operator accepts that if S2 later ADOPTs a
different ATR multiple, S5 pauses and may read UNDERPOWERED or SHADOW_INVALID.

Tier: runtime code (orchestrator/promotion logic): branch `rule-studies-run-concurrently`, a PR, targeted tests plus
`make local-ci ARGS="--profile quick"`. A design advisor traced the change end to end first.

## Why a code change beyond the cap
`rule_study_promotion.control_keys` listed the ATR multiple for S5 as well as S2. Cross-study adoption deferral
(`_cross_study_block`) then made S2 and S5 each defer while the other was unsettled: a mutual deferral that only
the 30-session stale-read expiry ended. Before this change `waits_for` (S5 after S2) was the only guard.

## Changes
1. `execution/rule_studies.py`: `MAX_ACTIVE_STUDIES` 2 -> 5; drop S5's `waits_for=("s2_atr_stop",)` (the mechanism
   stays); docstrings.
2. `execution/rule_study_promotion.py::control_keys`: `KIND_EXIT_RULES` returns `EXIT_RULE_KEYS` only. The multiple
   stays S5's pause input (`pause_reason`) and baseline check (`_exit_rules_baseline_reason`). Not touched:
   `rule_study_queue.control_keys` (records k_act).
3. Adopted alert: `_pauses_note` appends "Pauses <id> (<why>): no new legs; reads at its hard stop <date>" for each
   other active, unfrozen study the change pauses. Fail-soft.
4. Not built (operator Q4): per-study try/except in `run_rule_shadow`.
5. `webapp/src/api/mock.ts`: default fixtures cap 5; S4/S6/S5 due; waits_for kept as a mechanism fixture.
6. Tests: cap-2 mechanism tests keep a `cap_two` fixture; real-queue pins rewritten; new regression tests.
7. Docs (see the task file).

## Interaction table after the change
S2 adopts: deferred while S3 unsettled; pauses S3 (settled by then) and S5. S3: defers nobody; S5 defers on
S2/S3/S4/S6 (they list the exit keys). S6 defers on S3. The adoption block graph has no cycle (tested).

## Documentation updates
Append-only 2026-11-30 notes in `docs/experiments/{s3,s4,s5,s6}_*.md`; `docs/experiments/README.md` (cap, index rows,
adoption-ledger bound k*alpha); `docs/RUNBOOK.md` 3.27 and 3.31; `docs/architecture/execution.md`. CLAUDE.md/AGENTS.md
need no change (no rule, command or top-level fact there mentions the cap).

## Operator answers
Q1 S2 first (S5's frozen ADOPT is refused by hand). Q2 accept S5 ADOPT expiry while waiting on S4. Q3 disclose the S3
regime-floor overlap in S6's note, no new pause. Q4 build the alert, defer the shadow hardening.

## Rollout
Restart the daemon after merge (the Pilots API would show max 2 with five holders as over-cap). Activation happens at
the 18:15 ET weekday timer or `python scripts/rule_study_queue.py`.
