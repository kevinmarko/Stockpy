# batch-review-11-ui-docs-nits walkthrough

Base: b6e92452 (PR kevinmarko/Stockpy#1548). 2026-11-29.

1. RuleTests "results unlock" text: new `RULE_STUDY_VERDICTS` const in `webapp/src/api/types.ts`
   (the `RuleStudyVerdict` type derives from it); the text lists all five, NOT_COMPARABLE included.
   Test: RuleTests.test.tsx asserts every verdict is named.
2. `pilots/rule_studies.py::_split_reason(reason, state=None)` splits only a `queued` row's codes;
   `activation_*` free text (maybe a raw exception with "; ") stays one item. Test:
   `test_split_reason_only_splits_queued_codes`.
3. `pilots/experiments.py::_m1_unavailable` reads `BLIND_CUTOFF` via a function-local import
   (None, never a stale literal, if the import fails). Test: `test_m1_unavailable_cutoff_comes_from_the_study_module`.
   The literal in `pilots/paper_outcomes.py` / `pilots/dynamic_weights.py` `_m1_blinding` stays on purpose: it is the except branch taken when `module_sleeve_study` itself fails to import.
4. M1 rows: `build_m1_block` already skips `rows_loader` when frozen (lazy). A 30 s TTL cache on the rows
   was added in #1549 and **removed the same day** (`fix-m1-rows-cache-staleness`): it let a response's
   `m1_trips` lag the `n_closed` read beside it for up to 30 s, which `tests/test_m1_blinding.py::
   test_experiment_rows_blinded_before_freeze` caught on main (that file was not in #1549's targeted run).
   The rows are read per request again; the saving was small (one indexed query on a page that is not polled).
5. "six" allowlist wording: RUNBOOK 3.21 and the known issue fixed; dated 2026-11-29 notes beside the
   registered text in s2, s3 (two places), s4, s5. FEATURE_TIER_HISTORY and CLAUDE.md untouched (CLAUDE.md already says seven).
   s6's "the other six keys" is correct as is.
6. Help: glossary `rule study queue` and `m1 module sleeves`, linked from the `rule-tests` and
   `experiments` keyConcepts; no tunable numbers.
