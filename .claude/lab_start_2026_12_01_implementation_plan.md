# Lab start 2026-12-01: implementation plan

Branch `lab-start-2026-12-01`. Operator decision, 2026-11-30: the paper lab starts 2026-12-01
instead of 2027-01-04.

## Why
The scheduler froze the phase-1 backtest reads on 2026-11-28 (L1, L3, L5, L6; L9 benchmark only),
before the registered 2026-12-07 to 2026-12-23 window. Every gated arm and each group's control
passed the gate (paper eligibility only). L7/L8 have coverage-only passes; L2 and L4 still need
their own operator OKs and are untouched.

## Changes
- `settings.py`: `PAPER_LAB_START_DATE` default 2026-12-01.
- `execution/lab_registry.py`: `_PAPER_START` 2026-12-01. Fidelity and edge reads move by the same
  34 calendar days (the dates-move rule's "same amount"): 2027-04-01 -> 2027-02-26, 2028-01-03 ->
  2027-11-30. L4, L7 and L8 keep the registered dates (`_REGISTERED_*`) until their reads freeze;
  L2 keeps its own dates.
- Docs, dated notes only (registered text stays): `lab_README.md`, `l1`/`l3`/`l5`/`l6` study files
  (frozen read verbatim plus the new dates); RUNBOOK lab section, HOW_TO_GUIDE, `execution.md`,
  CLAUDE.md/AGENTS.md mirror line, two code comments, one known-issue line updated where they
  stated the start as current fact.
- Webapp mock and `LabLedgerPanel.test.tsx` follow the registry values.
- Tests: `test_lab_registry` (next_read dates), `test_paper_lab_ledger` (default),
  `test_pilots_experiments` (L1 row), `test_lab_scheduler` (second-pass idempotence pins the start
  later, because a 2026-12-01 start now legitimately lets the sleeve stage decide on that pass).

## Documentation step
Named above: lab_README, four study files, RUNBOOK, HOW_TO_GUIDE, architecture/execution.md,
CLAUDE.md and AGENTS.md (mirrors).

## Verification
Targeted tests for every importer of the changed modules, settings tests, agent-docs sync,
`scripts/local_ci.py --profile quick`, and a `git grep` of the old dates.
