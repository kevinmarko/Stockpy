# V3X left-tail diagnostic (backlog F4) — implementation plan

Operator-approved brief (coordinating session, 2026-11-25). Read-only diagnostic: no live paper rule,
setting, gate threshold, window, variant or trial count changes.

## Goal
Attribute the V3X (live paper-rules configuration) left tail — skew −2.96, kurtosis 106 in the
2026-11-21 Mac run (`docs/VALIDATION_STRATEGY_FIX_LOG.md` ~3561) — to specific rules, so the S2/S3
hypotheses are grounded. Compare against the family's harness-selected (passing) variant.

## Data
- Same data as the fix-log entry: `scripts/refresh_validations.py::_download_closes(
  _spy_plus_capped_universe(), 2005-01-01, today)` (FMP dividend-adjusted bars) →
  `_compute_paper_rules_family(closes)` (real SignalAggregator panel + PIT HMM from the macro store).
- The cloud container cannot reach FMP (403 at the egress proxy, no `FMP_API_KEY`) → the live numbers
  are NOT reproduced here. A seeded synthetic market (clearly labeled) exercises every code path, and
  the CLI's `--source fmp` runs the real thing on the operator's Mac.

## Changes
1. `validation/paper_rules_replay.py`: `SimResult.open_at_end` (additive, default empty list) — the
   positions still open on the last date, so the attribution can mark them. Returns/trades/counters
   are bit-identical (tests assert it). Each closed trade also records `entry_fee` / `exit_fee`
   (added during implementation: exact daily P&L reconciliation with costs).
2. `scripts/refresh_validations.py::_compute_paper_rules_family`: the bundle additionally returns
   `market`, `regimes`, `sim_kwargs` (additive keys; nothing else reads them).
3. New `validation/paper_rules_tail_attribution.py`:
   - `trade_ledger` — every closed + open-at-end trade, enriched with decision-date score, run-up,
     regime multiplier, entry ATR, weight, stop level, path stats (min ratio, worst overnight gap,
     gap-through-stop, guard-blocked-stop days, missing / stale / jump bars), budgeted vs excess loss.
   - `attribute_trade` / `attribute_worst_trades` — primary cause + all tags for the worst q (default
     2%, at least 1) trades: data quality > stop guard skip > gap through stop > stop unavailable /
     no stop rule > slow exit > position size > entry rule (run-up near cap, low regime
     multiplier, cooldown re-entry) > ordinary loss within the stop budget.
   - `position_daily_pnl` + `attribute_worst_days` — which positions drove the worst ~1% of days, with
     a reconciliation residual against the simulator's equity (never silently dropped).
   - `moment_decomposition` — skew/kurtosis on all days vs active days only (zero-inflation), and
     leave-worst-k-days-out sensitivity.
   - `rule_sensitivity` — Sharpe / DSR(1) / DSR(15, family variance) / skew / kurtosis / MaxDD with
     each candidate rule toggled (run-up cap, ATR stop, stop guard, cooldown, entry cap, sector cap,
     regime gate → none). The stop guard toggle patches the replay module's constant inside a
     context manager and restores it. Labeled in-sample, multiple-testing risk.
   - CLI `python -m validation.paper_rules_tail_attribution` (`--source synthetic|fmp`, `--start`,
     `--end`, `--tail-quantile`, `--out-dir`, `--json`).
4. Tests `tests/test_paper_rules_tail_attribution.py` — synthetic fixture with a planted catastrophic
   trade (stop guard skip; overnight gap through the stop; oversized position), daily P&L
   reconciliation, zero-inflation, toggles restore constants, CLI `--help`.

## Documentation step
- `docs/experiments/v3x_left_tail_attribution_2026_11.md` — method, data, synthetic demo tables
  (labeled), arithmetic on the published figures, the Mac command, "what this suggests for S2/S3"
  as hypotheses.
- `docs/VALIDATION_STRATEGY_FIX_LOG.md` — short entry pointing to the report.
- `.claude/v3x_left_tail_diagnostic_walkthrough.md`.

## Verification
Targeted tests (`tests/test_paper_rules_tail_attribution.py`, `tests/test_paper_rules_replay.py`,
`tests/test_refresh_validations.py`) then `.venv/bin/python scripts/local_ci.py --profile quick`.
