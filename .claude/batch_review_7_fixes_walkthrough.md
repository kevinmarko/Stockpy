# Batch review #7: walkthrough (2026-11-27)

Scope: #1509 (batch review #6 fixes, paper split markers) and #1510 (paper lab PR 1, L5/L6).
The review was done by a fresh read-only agent. It reproduced each finding before reporting it,
and each was reproduced again here before it was fixed.

| # | Sev | Finding | Fix |
|---|---|---|---|
| 1 | important | A missed reverse split; the ledger sold part of its old-basis position (which used up every real share), and the split was applied before the rest was sold. The close was re-booked, but 50 phantom shares stayed open at the old $10 basis. Their later sale booked +$4,495 of fabricated P&L with no marker, and `apply_split` then reported `already_applied`. `_replay_split` stops at the ending close, and `_apply_split_to_strategy` never looked at the leftover position. | `_replay_split` reports `fills_after_end`. A long remainder with no later fills is all phantom: the closes are re-booked with the position's leftover entry fees charged to the ending close (`_correct_old_basis_closes(..., ending_extra_cost=)`, which also reaches its Kelly row), and the position is deleted. Anything else (a short, later fills, a failed re-book) is not re-booked: its closes are marked unverified and the position is left for the operator. |
| 2 | nit | `--coverage-only` for L6 counted the empty volatility warm-up fills ("fewest 0 names held", inflated turnover). | The membership report uses `lab_price_books.from_first_holding`, the same trim the books use. |
| 3 | nit | The L5/L6 read started on the later arm's first fill day, when that arm had earned nothing yet and was paying its buy-in cost. One day in about 21 years, but it contradicted the dated notes and the registered timing. | `_later_start` returns the session after. The dated notes are corrected; no data has been read yet. |

**Why remove the phantom shares rather than skip.** `_skip` records the split once and leaves the
position, so a later sale would still book fabricated P&L that nothing marks. In the clean case the
correct state is known exactly: every real share was sold by the ending close. All the holding's
cost is already on that close (its new-basis entry), so removing the remainder needs no cash
adjustment. Only its leftover entry fees move, from the position to that close, because they were
paid on real shares. Check: cash = start + the sum of realized P&L, and equity = cash (tested).

**Residual (disclosed):** in the non-clean case the operator's eventual close of the leftover
position is not marked automatically. Resolve the split first. A short remainder could be removed
the same way, but the short-proceeds reserve accounting was not traced, so it fails closed instead.

**Defaults changed:** none. **Real-money effect:** none (paper ledger and a backtest runner).
**Paper effect:** only when a late reverse split hits a partly-sold holding (0 applied split rows
on the live ledger at the 2026-11-26 check).

**Verification:**
- New `tests/test_paper_split_phantom_remainder.py` (5): 4 fail on `origin/main`; the control
  (a fully-sold oversell) passes on both.
- Lab: 3 new or updated tests for the read start and the warm-up trim.
- Targeted (`tests/test_paper_*.py`, round-trip readers, model-trade policy, freeze status,
  transactions store, `test_pilots_api.py`, `tests/test_lab_*.py`): 1,625 passed.
- Quick gate: in the PR body.
