# Limit-entry replay: walkthrough

Measurement tooling only. Defaults changed: none. Trading behavior: unchanged.
No setting, no study registration, no database write.

## What was built

`scripts/replay_limit_entries.py` replays past main_pipeline BUY decisions on
stored daily bars to estimate whether a buy limit at `P0 − k × ATR0` beats
the market order, measured as implementation shortfall per signal (bps of
`P0`, costs included). It is the gating pre-read the review of the draft
limit-price study recommended. Method and biases:
`docs/experiments/limit_entry_replay.md`.

### Signal sources and the choice

| Source | What it holds | Why it may or may not be widest |
|---|---|---|
| `entry_decisions` taken | decision time, session, `fill_price` | exact, but only since the log shipped |
| `paper_orders` main_pipeline BUY fills | every paper BUY, `filled_avg_price` | widest; can include adds (first per symbol/day kept) |
| `paper_entry_snapshots` main_pipeline | one row per opened position | only orders with an entry context |
| `rule_shadow_legs` | copies of entries since the first study | coverage only, never wider |

`--source auto` picks the taken source with the most usable signals; ties go
to `entry_decisions`. Every run prints all four coverages. Skipped
candidates (`entry_decisions` skipped rows) are replayed and reported
separately, never pooled.

### Key decisions

- **ATR0** uses `validation.paper_rules_replay.compute_atr` (Wilder, the
  library `processing_engine.py` uses) on bars dated strictly before the ET
  decision date.
- **Decision-session low never counts** for a regular or post decision. No
  intraday bars are stored (checked in code and at run time), so a fill can
  first happen the next session. A pre-market decision's own session counts.
- **Expiry = market at the expiry session's close** (stated in the report).
- **Costs:** control and expiry pay the market cost (half-spread + 5 bps
  slippage); a limit fill pays fees only; a sensitivity charges limit fills
  the half-spread. Unknown market caps use the paper broker's unknown-cap tier.
- **Level check:** a regular decision's raw `P0` must lie inside its
  session's stored (adjusted) `[Low, High]` ± 0.5%, else `level_mismatch`
  (dropped, never rescaled). The residual dividend-adjustment bias is
  disclosed.
- **Read-only:** `db_config.create_readonly_db_engine`,
  `EntryDecisionStore(readonly=True)`, `HistoricalStore(readonly=True).read_stored_bars`.
  `--offline` (default) never fetches; `--no-offline` fetches missing bars in
  memory through the composite provider and never stores them.
- **Statistics:** week-clustered percentile bootstrap (seeded), paired
  arm − control difference, decomposition, forward 5/20-session returns of
  filled vs unfilled signals.

## Verification

- `pytest tests/test_replay_limit_entries.py`: 25 passed.
- Guard tests that scan the tree (env loading, yfinance, iterrows, network
  guard, call timeouts, settings census, bug hunter, artifact naming, process
  caches): 171 passed, 2 skipped.
- `make local-ci ARGS="--profile quick"`: see the PR body.
- Container run against the empty local DB: status `no_signals`, reason
  "no taken source has a usable signal", every source's table reported
  missing.

## Operator command (Mac)

Run it from a temporary worktree so the live checkout's branch is not
switched, with the live `.venv`'s interpreter:

```bash
git -C ~/Stockpy-live fetch origin limit-entry-replay
git -C ~/Stockpy-live worktree add /tmp/limit-replay origin/limit-entry-replay
cd /tmp/limit-replay && NO_VENV_REEXEC=1 ~/Stockpy-live/.venv/bin/python scripts/replay_limit_entries.py
cd ~ && git -C ~/Stockpy-live worktree remove /tmp/limit-replay
```

The worktree has no `.env`, so the database resolves from the defaults
(`~/.stockpy_local/quant_platform.db`). If the live `.env` sets
`DATABASE_URL`, `LOCAL_DATA_ROOT` or `OUTPUT_DIR`, export the same values
first. The report's header names the database file it read.

Then read the newest `limit_entry_replay_*.md` under
`OUTPUT_DIR/research/limit_entry_replay/`.
