# Freeze status: entry score / pre-entry run-up measurement (walkthrough)

Branch `freeze-status-entry-runup-metrics`. Measurement only; no trading behavior changed (allowed under the feature freeze).

## What changed
- `scripts/feature_freeze_status.py`: new `quality.entry_runup` block (JSON) and an "Entry score and pre-entry run-up" section (text). Existing keys are untouched; gate and exit codes are unchanged (a failure in the block degrades to the existing `quality.error` path).
- Per counted `main_pipeline` trade (closed + open, same exclusion rules): entry score from `paper_entry_snapshots.signal_score` (joined by `entry_snapshot_id`), 20d/60d run-up, result.
- Run-up: last pre-entry close / close N bars earlier - 1, using `price_bars` rows with `date < entry ET date` only (needs N+1 bars; otherwise None). Lookahead-free, pinned by a perturbation test.
- Result: realized return from entry/exit price (sign by side) for closed; latest stored close vs entry (`unrealized_pnl_pct`) for open, labelled `unrealized`.
- Summary: Pearson correlation of result with score / 20d / 60d over rows where both exist, with n (None plus reason when n < 5 or zero variance); mean result for score >= 90 vs < 90 with counts; entry clustering (distinct ET dates, largest day and share); exit mix by `close_reason`.
- Read-only: SQL reads on the store's engine; no network, no writes; missing table/bars/score gives None.

## Verification
- `pytest tests/test_feature_freeze_status.py`: 31 passed (6 new: pre-entry-only run-up with post-bar perturbation, missing/short bars None, correlation n<5, clustering/split/exit mix, open unrealized, end-to-end JSON+text on a tmp DB).
- Real read-only run against the live DB: see the PR/report; exit code 2 (still frozen).

## Docs
- Known-issues doc "Measuring before changing" paragraph now says the measurement exists.
- Script docstring lists the new block. `docs/HOW_TO_GUIDE.md` does not document the freeze-status report sections, so it was not changed.
