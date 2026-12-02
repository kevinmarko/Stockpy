# Batch review 16 fixes: implementation plan (2026-12-02)

Reviewed set: #1618 (review 15's fix PR), #1619, #1620, #1625, #1575, #1568. #1621 was read before its
deploy and goes to review 17. Four Sonnet reviewers ran in-session ($0 API).

## Operator decisions (2026-12-02, before any code)
1. br001: hold any queue intent whose decision was not priced off a live quote out of placement
   (`allow_place=false`), stricter only. Chosen over "evaluate() returns HOLD" and "leave as is".
2. br015: bound L1's VIX wait at 2 sessions, then fall back to the as-of print; a dated amendment.

## Work split
- br001 (real-money queue gating): main session, `execution/queue_builder.py`,
  `execution/agentic_preflight.py` (`DECISION_PRICE_NOT_LIVE` in `NON_RISK_GATE_REASONS`),
  `pipeline/production_steps.py` (warning).
- Lab fixes br014/br015/br017/br019 (Sonnet agent, worktree br16-lab): `execution/lab_registry.py`,
  `execution/lab_sleeves.py`, `scripts/lab_sleeve_build.py`, `scripts/lab_scheduler.py`, study notes.
- Reader fixes br004/br005/br008-br010 (Sonnet agent, worktree br16-minor).
- Each fix: a test that fails on origin/main 14691023 and passes after.

## Docs
`docs/known_issues/batch_review_16_fixes_2026_12.md` (+ README row), `docs/architecture/execution.md`
(queue builder rule, lab plan rule), `docs/experiments/l1_momentum.md` + `lab_README.md` dated notes.
CLAUDE.md/AGENTS.md: no rule change.

## Gate
Targeted tests over every test file importing a changed module, then `local_ci.py --profile quick`.
