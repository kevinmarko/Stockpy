# Lab marks never value an unapplied split (batch review 16 br013): implementation plan

Approved 2026-12-02 (plan mode).

## Context
The nightly lab pass values each lab sleeve as ledger qty x the FMP as-traded close of the pinned
session (`scripts/lab_sleeve_build.py::write_marks`). The daemon's `PaperCorporateActionsStep`
applies splits to the lab ledger, but if that day's split check failed or FMP listed the split
late, the pinned close is post-split while the qty is pre-split: a 2:1 split shows a fake -50%
mark, which feeds the lab safety stops (25% drawdown pause). lr018 covers only the opposite case
(a split applied after the close).

## Changes
1. Primary guard: a held name entered before the pinned session (or with an unknown entry time)
   needs a successful split check on the pinned session in the lab ledger
   (`corporate_action_checked_symbols`; the daemon writes that marker only after every listed
   split up to that day is applied). Missing -> `mark_gap` for the sleeve.
2. Backstop: `unrecorded_split_days` flags a session after the entry where
   (raw_t/raw_t-1)/(adj_t/adj_t-1) is beyond 1.2x either way and no ledger split
   (`PaperAccountStore.split_ex_dates`, new, read-only) is within 3 days -> `mark_gap`.
3. Unreadable split facts -> no marks at all (fail closed).

Unchanged: replay, targets, fills, lr018, NAV arithmetic; no setting or default. Stricter only.

## Docs
`docs/known_issues/batch_review_16_fixes_2026_12.md` (br013 fixed, footer 22/11/8),
`docs/architecture/execution.md`, `docs/architecture/testing.md`.
