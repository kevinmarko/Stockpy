# Paper-lab doc consistency — walkthrough (2026-11-27)

Operator: "go with your recons". This follows the six inconsistencies reported after
kevinmarko/Stockpy#1524. Plan: `.claude/paper_lab_doc_consistency_implementation_plan.md`.

## What was wrong, and what is settled now

| # | Disagreement | Settled as | Where |
|---|---|---|---|
| 1 | L1, L3 and L7 said paper needs "both arms" to pass the gate; L5, L6 and L8 said "only the treatment arm". Rule 4 stops a group whose control fails. | Each treatment arm **and the primary control** must pass. For L5, L6 and L8 that control is `lab/control/equal_weight`, a single sleeve whose one gate result decides all three. `lab/control/random` never stops a group. | lab_README item 1; L5, L6, L8 notes; registry |
| 2 | L5 to L8 called the Holm + L9 guard "proposed", conditional on a sign-off before their read. | The sign-off came first, so the condition is met and the guard binds them. | lab_README item 2; L5–L8 notes |
| 3 | Rule 2 and L9 still said the ledger was $50,000. | The ledger is $100,000 with $5,000 per arm. L9's no-paper default stays. | lab_README item 3; L9 note |
| 4 | Rule 1 said the universe was "for L1, L2 and L3". | It covers every stock group (L1–L3 and L5–L9) and both shared controls. L4 uses its own ETFs. | lab_README item 4 |
| 5 | "control" meant two different arms in the runner's output. | The keys are kept so frozen reads keep one format. The meanings are documented: `books`/`gate` `control` is the random sleeve; `labels.control` is the primary control. | lab_README item 5; `scripts/lab_backtest.py` docstring |
| 6 | The dated notes were out of date order. | Nothing is moved, because the files are append-only. Each note is read by its own date, and new notes go at the end. | lab_README item 6 |

### Why item 1 matters

Under the old L5, L6 and L8 wording, a passing treatment could have traded even if the equal-weight
control had failed and got no paper cash. Its paper d_t, and so its edge read, could then never be
computed. The settled rule closes that gap.

The change only makes those three groups stricter. Under the guard's timing rule, a group whose read
was already frozen keeps its old wording. The phase 1 backtest window is 2026-12-07 to 12-23, so
none is expected to be frozen yet. This session cannot see the operator's `OUTPUT_DIR/lab_studies/`,
and the note says so.

## Code

- **`execution/lab_registry.py`.** L5, L6 and L8 carry the settled condition, so the Experiments
  screen now shows "paper from 2027-01-04 only if the treatment arm and lab/control/equal_weight
  both pass the gate". This is display-only data.
- **`tests/test_lab_registry.py::test_paper_condition_requires_the_primary_control_to_pass`.** For
  every gate-worded condition:
  - a study read against its own arm must say "both arms";
  - a study read against a shared control must name that control, and never the random one;
  - L2 and L4, which state no gate wording, are pinned as the only exceptions.
  - Mutation check: putting L5's old wording back fails it.
- **`scripts/lab_backtest.py`.** Docstring only.

## Not changed

- Each study's original text.
- Every key in frozen reads.
- Settings, defaults and trading behaviour.

## Verification

- **Python tests:**
  - `tests/test_lab_registry.py` (41);
  - experiments, API, allowlist and lab-backtest (216);
  - the lab, paper-lab and rule-study family (939).
- **Webapp:** typecheck is clean, and `Experiments.test.tsx` passes (46).
- **Gate:** `local_ci --profile quick`, reported in the PR.
