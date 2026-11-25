# S2 guard-blocked disclosure (F3 remainder) — walkthrough

## Background
The paper ATR stop has a bad-price guard (`execution/paper_entry_rules.py::STOP_MIN_PRICE_RATIO` = 0.5): a
long below half its entry price is treated as an unadjusted split or bad print and is not stopped. In the S2
ATR-stop study this held a leg open in exactly the cases where a stop "would have fired", with no trace in the
ledger, so the comparison could not be analyzed honestly. #1439 fixed the backend: the ledger now records
guard-blocked cycles, the report discloses `guard_blocked_per_arm`, and the S2 doc explains that such legs
stay in their pair with their real later outcome (not counted as stop hits, not dropped).

## What this change adds
The disclosure was served by `GET /strategy/rule-studies` but invisible in the PWA. Now the S2 arm table on
the Rule Tests screen has a "Guard-blocked" column:
- control (A): the number of its legs the guard held;
- treatment (B, C): `legs (cohort pairs)`, where cohort pairs are the read's cohort entries in which this arm's
  or the control's leg was held;
- `null` from the API (legs unreadable) shows "unavailable", never 0;
- no column on an entry study (S3) or on a backend that predates the field.
A caption under the table says the legs are neither stop hits nor dropped.

## Why it is allowed before the read
`docs/experiments/s2_atr_stop.md` ("Guard-blocked stops") lists the Pilot progress block as one of the three
places the disclosure appears and states it never enters d, the bootstrap, the tail check or the verdict. The
per-arm Open/Closed/Lost counts are already shown before the read; this count is of the same kind.

## Verification
- `npm run --prefix webapp typecheck` clean.
- `RuleTests.test.tsx` + `RuleStudiesPanel.test.tsx`: 74 passed (4 new); `src/help`: 25 passed.
- Browser (vite dev, mock data): column and caption render at 1280 px and 390 px, no console errors, no
  horizontal page scroll. No live backend in this cloud session; the API shape is pinned by the existing
  `tests/test_pilots_rule_studies.py::test_progress_passes_the_guard_blocked_disclosure_through`.
- Quick local CI: see the PR.
