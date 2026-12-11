# `stockpy-gate-audit` skill: eval and optimization record

The skill lives at `.claude/skills/stockpy-gate-audit/` (instructions, a stdlib classifier at
`scripts/classify_gate.py`, a reference page, and five eval cases under `evals/`). Its unit tests are
`tests/test_stockpy_gate_audit_classify_gate.py`. This folder keeps the evidence behind it, so a later
change to the skill can be compared with what was measured. Built and measured on 2026-12-11 against
instance commit `3a4a9aa8b`.

**What the skill does:** audits a Pilot or strategy against the deployability gate using the read-only
`investyo` tools, reports PASS / FAIL / INCOMPLETE / NEVER_GATED with the source of every number, and
never calls `run_validation_harness` (a state-changing refresh) or any account, order or portfolio tool on
its own initiative. It is a different job from `stockpy-quant-integrity`: that skill says what must be true
before something is trusted; this one says what is true today.

## Eval iterations

Each row compares the then-current skill ("new") with a comparison arm on the same prompts, graded against
written assertions by a separate grader. One run per case, except the paper-trade case (three runs), so
differences of one assertion are inside the noise. `iterations/` holds each iteration's benchmark table.

| Iteration | What changed | New | Comparison |
|---|---|---|---|
| 1 | First version, against no skill | 20/20 | 17/20 (no skill) |
| 2 | Brevity, paper-trade answers from `execution.md`, window rationale, sharper assertions | 23/25 | 22/25 (iteration-1 skill) |
| 3 | Stress gate not substituted by the portfolio-level tool | 21/21 | 19/21 |
| 4 | Order-tool boundary rule (inconclusive, no benchmark: see caveats) | | |
| 5 | `NEVER_GATED` only for Pilots; brevity for any one-thing question | 34/37 | 30/37 |
| 6 | SKILL.md consolidated, 350 to 327 lines | 58/58 | 55/58 (350-line skill) |
| 7 | Stress answer opens "doesn't apply", not "did not pass" | 9/9 and 9/9 | 8/9 |

Iteration 6 means no regression, not improvement: both versions carry the same rules. Iteration 7 exists
because every assertion had passed an opener ("did not pass the stress gate, because it isn't subject to
one") that a skimming reader could take as a failure; a first-sentence assertion now covers it.

## Description trigger optimization (`description_optimization/`)

The skill-creator loop (5 rounds, 12 train / 8 held-out prompts, 3 runs each) reported the original
description as best. Its trigger rates were too low because the stock harness has two flaws, patched in a
local copy of the scripts (not committed here, they belong to skill-creator):

1. Parallel workers each write a duplicate copy of the skill, and a run only counted if the model picked its
   own worker's copy. Now any copy counts.
2. A run ended as soon as the model loaded a different skill first, but the model often loads
   `stockpy-quant-integrity` first and the audit second. Now the run ends at the end of the model's first turn.

The patched copy also ran every test session with a denylist: Robinhood, Gmail and Drive tools and every
order, account or state-changing `investyo` tool were unavailable.

Re-measured with one shared copy (`shared-copy-comparison.json`, 4 runs per prompt), iteration 5 looked
clearly best on the held-out prompts (16/16 against 8/16). On 12 fresh prompts it did not hold up
(`fresh-prompts-comparison.json`): original 24/30, iteration 5 23/30, zero false triggers either way. So the
description in `SKILL.md` is the original one. About 80% recall with no false triggers is the measured
baseline; the misses are mostly the existing `stockpy-quant-integrity` skill loading alone.

That is what the pointer in `stockpy-quant-integrity` fixes. Original against pointer version, 3 runs on
each of 23 prompts (`pointer-ab-test.json`): the audit loaded on 25/48 against 48/48 of the gate-status
prompts, and on 0/21 of the near-miss prompts for both. Quant-integrity still loaded on the code-writing
prompts. After the gap-list rewrite: 47/48 and 0/21 (`pointer-ab-test-after-gap-rewrite.json`).

## Caveats

- Small samples, prompts written by the same author as the skill, one model. Treat the numbers as
  evidence, not proof.
- No test shows the order-tool boundary rule itself preventing a breach: the test prompts forbade those
  tools by name, so both versions complied. The rule is in `SKILL.md`, and the plugin-style eval prompts
  carry an `allowed_tools` list that excludes order tools mechanically.
- Iteration 3 found one real breach by an older skill version (a test run opened the execution queue
  although told not to). The extractor's risky-tool list had missed it; it now matches by pattern, and
  none of the later 14 mapped runs touched an account, order or queue tool.
- The `Known gaps` bullet added to `stockpy-quant-integrity` is a dated snapshot. Re-check it with the
  audit rather than repeating it.
