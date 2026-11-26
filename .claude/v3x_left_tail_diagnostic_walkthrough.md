# V3X left-tail diagnostic (backlog F4) — walkthrough

Branch `v3x-left-tail-diagnostic`. Read-only, in-sample diagnostic; no live rule, setting, gate
threshold, window, variant or trial count changed.

## What changed
- `validation/paper_rules_tail_attribution.py` (new): trade ledger, primary-cause attribution of the
  worst 2% of trades, per-trade daily P&L with reconciliation, zero-inflation moment decomposition,
  leave-worst-k-days-out, one-toggle-at-a-time rule sensitivity (including S2's 2.0x / 3.5x arms,
  the regime floor, vetoes off and an approximation of the 2026-11-25 live config), and a CLI with
  `--source synthetic|fmp`.
- `validation/paper_rules_replay.py`: additive disclosures only — `SimResult.open_at_end` and
  `entry_fee` / `exit_fee` on each closed trade. Returns, P&L and counters are unchanged (the full
  `tests/test_paper_rules_replay.py` passes unchanged).
- `scripts/refresh_validations.py::_compute_paper_rules_family`: the bundle also returns `market`,
  `regimes`, `sim_kwargs` (no adapter reads them).
- `tests/test_paper_rules_tail_attribution.py` (new, 21 tests): planted catastrophic trades for
  each cause (guard slide, gap through stop, reverting bad bar vs persisting crash, split-ratio
  move never outranking a real cause), reconciliation with and without costs, zero inflation,
  PSR(0) == library single-trial DSR with the correction on, the guard patch restoring constants
  (also on error) and never touching `execution.paper_entry_rules`, the family bundle keys, CLI.
- Docs: `docs/experiments/v3x_left_tail_attribution_2026_11.md` (report + S2/S3 hypotheses),
  `docs/VALIDATION_STRATEGY_FIX_LOG.md` (2026-11-25 entry).

## Honest status
- The real V3X replay was NOT run: no FMP key and FMP is refused by the egress proxy (403) in the
  cloud container, and there is no macro store. The CLI's `--source fmp` reuses the fix-log entry's
  exact data path for the operator's Mac.
- The one quantitative claim about V3X is arithmetic on already-published figures (PSR 0.9196 vs the
  published DSR 0.919; tail cost ~0.007 of DSR; zero-inflation reading of the moments), labelled as
  such.

## Design decisions worth knowing
- A >= 40% move is a data-quality flag only if it reverts (a bad bar); a crash that persists is not a
  data error. A persisting move at a split ratio is an informational tag ranked below every real cause.
- The stop guard is the primary cause only when >= 25% of the loss came after it first skipped the
  stop; a gap that took the loss in one move is gap risk (a stop cannot prevent it). The synthetic
  CRSH trade demonstrates this: guard tagged, gap primary, and the guard-off toggle moves Sharpe
  only +0.037.
- PSR(0) is computed locally because the library's single-trial DSR returns a legacy 1.0 unless
  `VALIDATION_DSR_SINGLE_TRIAL_CORRECTION_ENABLED` is on; a test pins it equal to the library with
  the correction on.

## Verification
See the PR body for the targeted tests and the `local_ci.py --profile quick` table.
