# Paper account equity didn't say when it included a cost-basis mark (2026-11)

**Status: Fixed (2026-11-26), branch `paper-fill-realism-followups`. Paper ledger only; additive.**
Audit: `.claude/paper_fill_realism_audit_2026_11_findings.md` §6, proposal P5.

## What was wrong

When a paper position has no live mark, `PaperAccountStore` values it at cost so equity stays
defined, and flags it on `PositionSnapshot.mark_is_estimated` and `last_unpriced_symbols`.
`AccountSnapshot` had no such flag. A consumer that reads only `get_account().equity` (a
display, an export, a new caller) could not tell that the equity included a placeholder. The
current trading consumers also read the positions, so none of them acted on a wrong figure; this
closes the gap for the next one.

## Fix

`AccountSnapshot.mark_is_estimated: bool = False`, added as the last field, so positional
constructors (`AccountSnapshot(equity, cash, buying_power)`) are unchanged.
`PaperAccountStore.get_account()` and `get_account_and_positions()` set it when any open position
was valued at cost in that read. Every other source (Robinhood snapshots, historical rows, test
fakes) keeps the default False. Fixture: one position, no quote → `True`; quote available →
`False`; flat account → `False`.

Test: `tests/test_paper_fill_realism_audit_2026_11.py::TestAccountSnapshotMarkIsEstimated`.
