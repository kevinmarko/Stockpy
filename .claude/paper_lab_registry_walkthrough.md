# Paper-lab registry — walkthrough (2026-11-27)

Operator: "yes build the lab registry", the follow-up kevinmarko/Stockpy#1522 left open.

Plan, approved: `.claude/paper_lab_registry_implementation_plan.md`.

## Why

The lab's studies were pre-registered in docs only: `docs/experiments/lab_README.md` and
`l1`–`l9_*.md`.

The Experiments screen could show a lab arm only after it traded on the lab ledger, which does not
exist until 2027-01-04. Every lab row said "no machine-readable lab registry yet" for its ETA and
control.

## What changed

| Where | Change |
|---|---|
| `execution/lab_registry.py` (new, stdlib leaf) | `LAB_STUDIES` covers L1–L9. Each study has its group, title, doc, status and registration date; its arms and their roles (treatment or control); its primary control; and the doc's own wording for the paper condition and any operator-OK reason. It also has the planned start, the fidelity and edge read dates, and the planned n. `SHARED_CONTROLS` holds `lab/control/equal_weight` (primary for L5, L6 and L8) and `lab/control/random` (sanity floor). Helpers: `planned_sleeves()`, which returns the 15 possible paper arms; `planned_sleeve_dicts()`; `study_for_sleeve`; `next_read`; and `DATES_MOVE_RULE`, which is lab_README's text. |
| `pilots/experiments.py` | `_load_lab_registry` is a new source. `_lab_rows` now combines the registry and the lab ledger, as described below. |
| `webapp/…/SleeveDetailDrawer.tsx` | Any row with a `doc_path` that is not a rule or shadow arm shows "Study notes: <doc>". Before this, only rule and shadow arms did. |
| `webapp/src/api/mock.ts` | Real registry ids: L1 managed and raw, L4 trend (needs the operator's OK), L5 losers, and the shared equal-weight control. |
| `docs/experiments/lab_README.md` | An appended, record-only dated note. No pre-registered text changed. |

`_lab_rows` now lists every planned arm, plus any traded id the registry doesn't know, which is
still shown, never dropped. Each planned row has:

- **group:** the study slug; the shared controls go in a `control` group.
- **control:** the study's control sleeve, or "this row is the control (for …)".
- **next read:** the planned read date, with `DATES_MOVE_RULE` as the reason it may move.
- **doc:** the study's own doc.
- **status:** "L1: paper from 2027-01-04 if both arms pass the gate"; L2 and L4 show the operator-OK
  reason.
- **counts:**
  - before the lab starts: 0, because nothing can have traded;
  - after it starts: the lab ledger's counts;
  - if the lab has started but the ledger can't be read: None, with the reason.

No-peek is unchanged: no rate metrics until a group's read. `NO_LAB_REGISTRY` is now only the
fallback for when the registry fails to load.

## Keeping it automatic and honest

`tests/test_lab_registry.py` ties the registry to the docs in both directions.

Each registered value must appear verbatim in its doc, compared with whitespace and emphasis
collapsed:

- the H1 and status;
- the paper condition and any operator-OK reason;
- the planned n, start and read dates;
- every sleeve id.

In the other direction:

- every `lab/<group>/<arm>` id that a study doc states must be registered;
- every `l<N>_*.md` doc must have an entry. So a new L10 doc fails until it is added, and once added
  it shows up in the UI.
- the shared controls must match the code's constants and be mentioned by the studies that use them;
- there must be 15 arms, matching lab_README's cash table.

I mutation-checked the guards. A wrong read date fails 7 tests, a reworded L4 reason fails its test,
and a removed L8 entry fails 5.

## Doc inconsistencies found (not changed here; reported to the operator)

The registry keeps each study's own wording:

1. **Gate wording differs.** L1, L3 and L7 say "both arms", while L5, L6 and L8 say "treatment
   only". lab_README R:87-89 says a failing control stops the group, and the code also gates the
   random control.
2. **The guard's status is out of date in L5–L8.** Those files still call the Holm + L9 guard
   "proposed". lab_README R:392-397 says it is signed off and in force.
3. **Stale cash text.** L9 says "the $50,000 ledger", and rule 2 (R:79-80) still recommends
   $50,000. The final figures are $100,000 for the ledger and $5,000 per arm (R:465-470).
4. **Rule 1 (R:62)** says the universe is for L1–L3, but L5–L9 use it too.
5. **"control" means two things in the code.** In `lab_books` and `lab_backtest` it is the random
   sleeve; `labels.control` is the study's own control arm.
6. **Dated notes are out of order** in lab_README: the 2026-11-27 notes sit before the 2026-11-25
   ones.

## Verification

- **Tests:**
  - `tests/test_lab_registry.py`: 33 tests.
  - The experiments, API and allowlist suites: 181 together with the registry tests.
  - Webapp: `Experiments.test.tsx` (46) and the drawer tests.
- **Live shape:** `compute_experiments()` before the lab exists returns 15 lab rows, grouped by study
  plus the controls:
  - next reads are 2027-04-01, and 2027-05-03 for L2;
  - controls are correct;
  - L4 carries the operator-OK reason;
  - the JSON is strict.
- **Browser:** headless Chromium shows the lab block with one sub-block per study, the planned read
  dates and the drawer's study doc, with no console errors.
- **Gate:** `local_ci --profile quick`, reported in the PR.
