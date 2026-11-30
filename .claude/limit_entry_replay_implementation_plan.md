# Limit-entry replay: implementation plan

Branch `limit-entry-replay`. Measurement tooling only: a read-only offline
script, its tests and docs. No trading behavior, no settings, no study
registration.

## Why

The draft S7 limit-price study (ATR-offset LIMIT entries vs market entries)
was reviewed with the verdict REDESIGN. The operator approved the review's
recommended first step: a gating replay on stored daily bars, measuring the
execution shortfall of the full policy "limit for a fixed window, then market
at expiry", before any forward study is registered.

## What gets built

1. `scripts/replay_limit_entries.py` (read-only, offline by default).
   - Signal sources, each read through a read-only engine:
     `entry_decisions` taken rows (`EntryDecisionStore(readonly=True)`),
     `paper_orders` filled main_pipeline BUYs, `paper_entry_snapshots`
     main_pipeline entries. `rule_shadow_legs` is counted for coverage only
     (it copies main_pipeline entries, never wider than the ledger).
     `--source auto` picks the taken source with the most usable signals and
     the report shows every source's coverage. `--source candidates` replays
     the skipped BUY candidates of `entry_decisions` separately, never pooled.
   - `P0` = the decision-time price (the market fill for taken sources, the
     logged decision price for candidates). ATR0 = ATR(14) (the replay's
     `validation.paper_rules_replay.compute_atr`, Wilder via pandas-ta) on
     stored daily bars dated strictly before the ET decision date.
   - Arms: control (market at `P0` + market cost); limit at `P0 − k×ATR0`
     for each `--k` (default 0.25, 0.75) and a reported grid.
   - Fill rule on daily bars: the decision session's own bar never counts
     for a regular or post decision (no intraday bars are stored; checked);
     a pre-market decision's own regular session does count (wholly after
     the decision). Then the next `--expiry-sessions` sessions. Fill when
     `Low <= limit` at `min(limit, Open)`. Unfilled: market at the expiry
     session's close.
   - Costs from `execution/cost_model.py::TieredCostModel`: market orders
     pay half-spread + slippage; limit fills fees only; sensitivity with
     limit fills paying the half-spread.
   - Metrics: shortfall vs `P0` in bps per signal; per arm mean, median,
     week-clustered bootstrap CI, fill rate, filled/expired means, the
     decomposition, the paired difference vs control with CI; forward 5/20
     session returns for filled vs unfilled signals.
   - Output: markdown + JSON under `settings.OUTPUT_DIR/research/limit_entry_replay`.
2. `tests/test_replay_limit_entries.py`: perturbation (bars after the
   decision; the decision session's low), fill rule (gap fill, at-limit
   fill, expiry), shortfall arithmetic, missing bars as gaps, read-only DB.
3. Docs: `docs/experiments/limit_entry_replay.md`, a row in
   `docs/experiments/README.md`, `docs/architecture/testing.md`; task and
   walkthrough artifacts in `.claude/`.

## Documentation step

`docs/experiments/limit_entry_replay.md` (method, biases, how to run),
`docs/experiments/README.md` (a pre-read section row), `docs/architecture/testing.md`
(the new test file). No CLAUDE.md/AGENTS.md change: no rule or command changes.

## Verification

`pytest tests/test_replay_limit_entries.py`, `make local-ci ARGS="--profile quick"`,
and one run of the script in the container (empty DB: must report no signals with a reason).
