# Paper lab phase 0: walkthrough

## What changed

- `docs/experiments/lab_README.md`: the lab's shared rules. Key teaching
  point: a 12-month paper run of two near-twin sleeves (ρ = 0.95) can only
  detect a Sharpe gain of about 0.79, so each group is judged on its
  backtest, and paper trading checks fidelity and "not clearly worse".
- Six study files, each filling the 10-field template of
  `docs/experiments/README.md`. L4 is marked proposed, not registered.
- `scripts/build_lab_universe.py`: the universe rule, as a pure function
  (`select_universe`) and a read-only DB wrapper (`build_universe`).
- `docs/experiments/lab_universe_exclude.txt`: ETFs, funds and index
  proxies to keep out of the stock groups (`price_bars` has no asset type).

## How to try it

    python scripts/build_lab_universe.py                 # dry run, latest day
    python scripts/build_lab_universe.py --as-of 2026-12-31 --json | head

Read the selected names, add any ETF that slipped through to the exclude
file, and on 2026-12-31 save the snapshot:

    python scripts/build_lab_universe.py --as-of 2026-12-31 \
        --write docs/experiments/lab_universe_2026-12-31.json

## Verification

See the PR body for the test output.
