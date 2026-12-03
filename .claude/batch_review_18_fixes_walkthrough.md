# Batch review 18 fixes: walkthrough (2026-12-03)

Base `origin/main` 813c2256. The new tests were run on the unchanged source first (fail-before), then the fix was
applied. Known-issues doc: `docs/known_issues/batch_review_18_fixes_2026_12.md`.

| Finding | Change | Fail before | Pass after |
|---------|--------|-------------|------------|
| br001 | `execution/paper_liquidity.py::_with_raw_volume`, called from `_eod_store_daily_bars` when the adjusted frame has < `MIN_SESSIONS` finite volumes | `tests/test_paper_liquidity_eod_store.py`: 5 failed (no split, split in window, old split, raw missing, too few raw volumes), 15 passed | 26 passed with `test_batch_review_14_paper_liquidity.py` |
| br002 | `pilots/retrospective_composer.py::_evaluate_trade_excursion`: input validation, `_finite_or_none` | `tests/test_retrospective_composer.py`: 13 failed (11 input cases, inf MAE, inf edge/slippage) | all pass |
| br003 | same: `bridge_reached` False when the evaluation raised or never ran | `test_evaluator_exception_reports_bridge_not_reached` failed (14 failed in total with br002; the finite and bridge-ran controls passed) | all pass |
| br004 | open, no code | n/a | n/a |
| br005, br006 | no action | n/a | n/a |

Raw fail-before output: `/home/user/wt-br18-evidence/fail_before.log` (container).

Narrative check: `build_trade_narrative(bridge_reached=False)` renders "trade did not reach evaluation bridge", accurate for
an evaluation that raised or never ran; unchanged.

Gate: targeted tests (paper_liquidity, retrospective, pilots_retrospective, eod_bar_store, lab_sleeve, fmp_client,
the single-store guard, the call-timeout guard, the known-issues doc parsers, naming and docs-sync tests): 791 passed;
then `local_ci --profile quick` (table in the PR).
