# One-off backfill of pre-#1484 Kelly rows (plan)

Operator request (2026-11-27): "Yes, write the one-off correction script". Before PR #1484 a late
split re-booked a bridged paper close but left its transactions `trades` row on the old basis,
flagged `kelly_ledger_rows_not_corrected=N`. #1484 corrects new cases; this corrects old ones.

1. `scripts/backfill_split_kelly_rows.py`: dry run by default, `--apply`, `--json`, `--db-url`.
   - It reads each split's `detail_json` `closed_trades_corrected[*]` with `kelly_row_not_corrected`.
   - It verifies the paper close (bridged to that id, at `new_entry`) and the trades row (closed,
     same symbol and shares, at `old_entry`), then corrects through
     `TransactionsStore.correct_split_rebooked_entry` (audited).
   - Rows already corrected are reported as such; anything else is a problem (exit 1).
   - A split effect whose rows are all done gets `kelly_ledger_rows_not_corrected` renamed to
     `kelly_ledger_rows_backfilled` (off attention).
   - Reinstated holdings from before #1484 (closes not tagged partial) are listed, not changed.
2. Tests: `tests/test_backfill_split_kelly_rows.py` (dry run writes nothing; apply corrects, audits
   and clears attention, and Kelly reads the new return; idempotent; mismatch left alone with exit 1;
   no-op).
3. Docs: `docs/known_issues/paper_corporate_actions_2026_11.md`,
   `docs/architecture/webapp-and-gui.md` (scripts list).
4. Gate: targeted tests + `make local-ci ARGS="--profile quick"`.
