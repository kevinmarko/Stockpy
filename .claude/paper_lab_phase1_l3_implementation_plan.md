# Paper lab phase 1, study L3: implementation plan

Study file: `docs/experiments/l3_quality.md`. Stacked on the L1 PR
(branch `paper-lab-phase1-backtests`), which it reuses: the universe rule,
the simulator, the random control, the bootstrap read and the harness gate.

## Pieces

1. `validation/lab_quality.py` (pure functions, no I/O)
   - `zscore`: winsorized cross-sectional z with a minimum count and the
     1e-12 degenerate-std guard.
   - `sector_neutral_composite`: per peer group, per input z, then the mean
     over the inputs a name has.
   - `multifactor_composite`: the `_xsec_zscore` composite of low volatility
     and small size.
   - Point-in-time readers: `edgar_inputs_asof` (filed date),
     `visible_reports` (report date and write date), `earnings_yield_volatility`,
     `fundamentals_inputs_asof`, `low_vol_asof`, `multifactor_inputs_asof`.
   - `build_l3_books`: quarterly quality, multifactor and random-control
     books through `lab_books.simulate_book`, plus a coverage log.
   - `coverage_by_year`.
2. `scripts/lab_backtest.py --study l3`
   - `read_fundamentals` (read-only), `load_edgar_facts` (throttled client,
     `--facts-cache`), `default_sector_map`.
   - `l3_universe` first, so EDGAR facts are fetched only for names that
     are ever in the universe; then `run_l3`.
   - `--coverage-only`: coverage table, no returns, no gate, cannot freeze.
   - The text read names each study's arms (`labels`).
3. Dated notes in `l3_quality.md` and `lab_README.md` for every choice the
   study left open, written before any data was read.

## What it never does

No orders, sleeves, Pilot or settings changes. Database reads use SQLite
`mode=ro`. EDGAR is read through the existing throttled client. A file is
written only by `--facts-cache`, `--bars-cache` (operator's own paths) and
`--freeze` (once).

## Verification

- Unit tests for every reader and composite, including sector neutrality,
  missing inputs never filled, split invariance of the earnings-volatility
  input and whole-row report selection.
- Lookahead: every input changed from a fill day on (prices, EDGAR rows
  filed then, fundamentals reported or written then) moves no pick up to
  that fill and no return before it. Mutation-checked with three planted
  leaks (EDGAR rows 60 days ahead, volatility window 3 days ahead,
  fundamentals rows 60 days ahead with the write-date check removed):
  each one fails the test.
- Runner tests on a temporary database: coverage-only computes no return
  and leaves the database unchanged; the read gates all three arms; the
  facts cache is reused; `read_fundamentals` drops undated rows.
