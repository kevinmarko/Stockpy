# Lab step marked the whole lab book on idle cycles (2026-12)

**Status: fixed (2026-12-03), branch `lab-sleeves-mark-only-with-work`.**

## Symptom

Live log, 2026-12-03 ET cycles at 10:2x, 11:2x and 12:2x: `lab_sleeves finished in 169.28s / 209.61s / 207.85s`,
while `lab_sleeves_status.json` showed every sleeve skipped ("rebalance done", "no target", or a safety-stop
fail-closed hold) and 0 orders. The lab holds about 430 names; each cycle quoted all of them (the FMP per-symbol
path hit its 20 s budget after about 50 and the rest went to the fallback provider). Operator rule: hourly live
quotes only for symbols we would trade.

## Cause

`execution/lab_sleeves.py::run_lab_sleeves` called `broker.get_open_positions()` and `broker.get_account()` right
after opening the lab broker, before deciding which sleeves had work. On the lab ledger both go to
`PaperAccountStore`, which MARKS every open position at a live quote, and it did so twice (once per call). Nothing
in the per-sleeve skip loop (targets, `trading_status`, plan and status reads) reads positions, account, stats or income.

## Fix

The work list is built first. With no work the report is returned (`ran=True`, reason "no lab sleeve has a plan or
order this cycle (positions not marked)") after the same pushes and status-file write as before, with no position,
account or quote call. With work, the book is marked once through the new `FMPPaperBroker.get_account_and_positions`
(`PaperAccountStore.get_account_and_positions`: one read, one mark, the two agree); a broker without it falls back to
the two reads. Stats and income (DB reads) moved after the empty-work return. The lab-ledger identity check still runs
before any mark. No setting, threshold or default changed; orders are identical.

Tests: `tests/test_lab_sleeves.py` (`test_every_sleeve_skipped_marks_nothing_and_quotes_nothing`,
`test_no_targets_marks_nothing_and_keeps_the_targets_missing_push`, `test_a_sleeve_that_is_not_trading_ok_marks_nothing`,
`test_a_cycle_with_work_marks_the_book_exactly_once`, `test_a_broker_without_the_combined_read_still_works`).
Plan and walkthrough: `.claude/lab_sleeves_mark_only_with_work_*.md`.
