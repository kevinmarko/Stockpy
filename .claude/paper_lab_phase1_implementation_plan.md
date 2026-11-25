# Paper lab phase 1: implementation plan (backtest gate, L1 first)

Stacked on phase 0 (PR #1394). Draft PR only; nothing trades, nothing merges
without the operator.

## Goal

Give every lab strategy group a reproducible backtest read: each arm through
the existing harness gate, and the pre-registered primary metric d_t
(treatment minus control, net daily) with its one-sided moving-block
bootstrap. This PR builds study L1 (risk-managed vs raw momentum) end to end.
L3 (quality composite) follows in its own PR because it needs the EDGAR
facts and `fundamentals_history` inputs.

## Why not a `STRATEGY_REGISTRY` adapter

`scripts/refresh_validations.py` hands multi-name adapters closes and a
current share count only. L1's registered rules also need volume (the point
in time 500-name universe), VIX (the crash filter), a paired comparison of
two arms, and per-trade costs. Forcing that through the registry would change
the shared download path for every strategy. Instead:

- `validation/lab_books.py`: pure arm rules and a buy-and-hold simulator.
  Phase 2's live sleeves are meant to call the same selection functions.
- `validation/lab_stats.py`: the registered test (moving-block bootstrap,
  20-day blocks, 10,000 draws, seed 20261125, one-sided p both ways), plus
  Sharpe, drawdown, rho and the detectable-gain formula.
- `scripts/lab_backtest.py`: fetches bars, builds the universe, runs the
  books, runs each arm through `StrategyValidationHarness` with
  `record_to_history_db=False` and its own reports folder, prints the read,
  freezes it only with `--freeze`.

The harness gate itself is unchanged and reused as is.

## Choices made before any data is read (recorded as dated notes)

1. Universe prices: the backtest fetches FMP `non-split-adjusted` bars for
   the universe rule over the whole span, instead of `price_bars` from 2015.
   Split-adjusted history puts old prices far below what traded, which
   would misapply the $5 floor; one source also removes a 2015 seam.
2. Timing: signal at the month-end close, fill at the next session's close,
   returns from the session after. No decision sees the price it trades at.
3. Costs: `TieredCostModel` per trade, large-cap spread tier (no market cap
   passed); the harness's flat turnover charge is set to 0 so costs are not
   charged twice.
4. Cash earns 0% (conservative for the managed arm, which holds cash).
5. The comparison window starts at the managed arm's first fill, after its
   126-session volatility warm-up: about 2006-07 to 2026-11, 20.4 years, not
   the 21 in the study file. The power line moves from 0.24 to about 0.25.
6. Missing VIX: a month with no VIX print in the last 5 sessions counts as
   "crash filter not triggered" and is counted in the report.

## Verification

- `tests/test_lab_stats.py` (10), `tests/test_lab_books.py` (21),
  `tests/test_lab_backtest.py` (11). Two lookahead tests: prices after a day
  T cannot move any return up to T, and prices from a fill day on cannot move
  the names chosen for that fill (mutation-checked: a one-day lookahead in
  the momentum score makes the second test fail).
- `tests/test_scripts_bootstrap.py` covers the new script.
- Not run here: `make local-ci ARGS="--profile quick"` and the real harness
  (the sandbox lacks the project's dependencies). Both need the operator's Mac.

## Operator run (when ready)

    python -m scripts.lab_backtest --study l1 --bars-cache ~/lab_l1_bars.pkl
    python -m scripts.lab_backtest --study l1 --bars-cache ~/lab_l1_bars.pkl --freeze

The first is a dry run. About 1,500 symbols times two FMP bar variants.
