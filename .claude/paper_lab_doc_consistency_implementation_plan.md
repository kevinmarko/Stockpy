# Paper-lab docs: settle the six inconsistencies — implementation plan (2026-11-27)

Operator: "go with your recons". This approves the recommendations made after
kevinmarko/Stockpy#1524, which found six places where the lab's pre-registered files disagreed.

The rule: pre-registered files change only by appending dated notes. Nothing already written is
edited or moved.

## Decisions (the recommendations, now operator decisions)

1. **Gate (rule 4).** A group paper trades only if each treatment arm **and its primary control**
   pass the gate.
   - L5, L6 and L8 previously read "only if the treatment arm passes the gate". They now read "only
     if the treatment arm and lab/control/equal_weight both pass the gate".
   - `lab/control/random` is never a primary control, so its failure stops no group.
   - Why: rule 4 already stops a group whose control fails. Without its control on paper, a group's
     paper d_t cannot be measured.
   - Timing caveat: this makes L5, L6 and L8 stricter, so a group with an already-frozen read keeps
     its old wording.
2. **Guard in force for L5 to L8.** The guard's sign-off came before any read, so the condition in
   their files ("if signed off before this group's read") is met.
3. **Cash.** The ledger is $100,000 with $5,000 per arm. This supersedes rule 2's "$50,000
   recommended" and L9's "$50,000 ledger". L9's no-paper default stays.
4. **Universe (rule 1).** It covers every stock group (L1–L3 and L5–L9) plus both shared controls.
   L4 uses its own ETFs.
5. **"control" in the runner's output.** The keys are kept so that every frozen read keeps one
   format. The two meanings are documented in lab_README and the runner docstring.
6. **Note order.** Nothing is moved. Each note is read by its own date, and new notes go at the end.

## Changes

| File | Change |
|---|---|
| `docs/experiments/lab_README.md` | One appended note covering items 1–6. |
| `l5_*.md`, `l6_*.md`, `l8_*.md` | An appended note for items 1 and 2. |
| `l7_*.md` | An appended note for item 2. |
| `l9_*.md` | An appended note for item 3. |
| `execution/lab_registry.py` | Carries the settled L5, L6 and L8 condition; docstring updated. Display-only data: no trading code reads it. |
| `tests/test_lab_registry.py` | New guard: every gate-worded paper condition requires the primary control to pass. Mutation-checked. |
| `tests/test_pilots_experiments.py` | Updated status string. |
| `webapp/src/api/mock.ts` | Updated status string. |
| `scripts/lab_backtest.py` | Docstring only: the two meanings of "control". |
| `docs/architecture/{execution,testing}.md` | Docs step: entries updated. |

No settings, defaults or trading behaviour change.

## Verification

- `tests/test_lab_registry.py`
- `tests/test_pilots_experiments.py`
- the lab, paper-lab and rule-study test family
- webapp typecheck and `Experiments.test.tsx`
- `local_ci --profile quick`
