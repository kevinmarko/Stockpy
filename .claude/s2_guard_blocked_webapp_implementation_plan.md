# S2 guard-blocked disclosure on the Rule Tests screen (backlog F3, remainder) — implementation plan

Branch `s2-guard-blocked-outcome`. Operator request: "now do F3 from the backlog".

## Finding
F3's backend already merged in #1439 (commit 7a18aeec): `rule_shadow_legs` records `guard_blocked_cycles`,
`guard_min_price_ratio` and `guard_first_blocked_at` when the `STOP_MIN_PRICE_RATIO` = 0.5 guard holds a
stop the arm's multiple would have fired; `execution/rule_study_read.py::guard_blocked_counts` builds
`guard_blocked_per_arm`; `docs/experiments/s2_atr_stop.md` ("Guard-blocked stops") documents how the read
counts them; `pilots/rule_studies.py` serves it in `progress`. The guard and every exit are unchanged.

The one gap: the webapp neither typed nor rendered `progress.guard_blocked_per_arm`, so the operator could not
see the disclosure on the Rule Tests screen.

## Scope (webapp only; no Python, no execution change)
1. `webapp/src/api/types.ts`: `RuleStudyGuardBlocked`, optional `guard_blocked_per_arm` on `RuleStudyProgress`.
2. `webapp/src/api/mock.ts`: honest fixtures (collecting S2: C has 1 blocked leg, A/B a real 0; read-point
   fixture too). Data-unavailable fixtures keep `progress: null`.
3. `webapp/src/screens/RuleTests.tsx`: "Guard-blocked" column in the S2 arm table (control: legs; treatment:
   legs (cohort pairs)); "unavailable" (never 0) when null; no column on entry studies or an older backend;
   a caption saying the legs are neither stop hits nor dropped.
4. Help glossary "guard-blocked stops"; `docs/architecture/observability-and-apis.md` note.

## Pre-registration check
The S2 doc places `guard_blocked_per_arm` in "the frozen read, the CLI text and the Pilot progress block" and
says it never enters d, the bootstrap, the tail check or the verdict. Showing it before the read is therefore
within the registered design. No arm, metric, planned n, read point or adoption logic changes.

## Tests
`RuleTests.test.tsx`: S2 cells per arm, no column on S3, null → "unavailable", absent key → no column.
Gate: webapp typecheck, touched vitest files, browser check, `scripts/local_ci.py --profile quick`.

## Defaults changed
None.
