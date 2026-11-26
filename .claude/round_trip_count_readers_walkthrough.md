# Round-trip count readers: walkthrough (batch review #4, findings 4/6/7)

2026-11-26. Built in the orchestrating session. The worker session asked for
the operator's own go-ahead, and the operator's standing instruction was "fix any
issues found; keep going".

## Why

#1481 made one position round trip one trade in the freeze count, the probe
gate and Kelly. A participation-capped exit spread over several cycles writes
one `paper_closed_trades` row per cycle, so those readers merge the rows. Three
other readers still counted per row (batch review #4):

| # | Where | Bug |
|---|---|---|
| 4 | `pilots/paper_outcomes.py`, `observability/trade_postmortem.py` | Counted each close row as a trade, and applied an exclusion per row, not per round trip. Neither dropped option contracts. A 90-share position sold 30 at a time showed as 3 trades in win rate, expectancy, Sharpe proxy and module attribution. The freeze count says 1, and the same Pilots payload carries `kelly_pace`, so the screen showed both numbers. |
| 6 | `main_orchestrator._model_paper_closed_count` | An excluded option contract was subtracted twice: once directly, then again through `filter_model_trades`, which also drops options. Latent, since main_pipeline books equities only. |
| 7 | `main_orchestrator._execute_broker_orders` | Ran the count's sync DB reads (up to 4 queries plus a schema reflection) on the event loop. Each call also built a private engine that was never released. |

#1490's Experiments leaderboard takes its sleeve counts and main_pipeline rate
metrics from `paper_outcomes`, so it inherited the per-row count (its basis note
said so). Its detail view excluded per row.

## What changed

- **`execution/model_trade_policy.py`:** new `excluded_round_trip_flags(rows)`.
  It is `filter_model_trades`'s round-trip exclusion rule for dict rows. It
  raises on an unusable row, so a caller can disclose that exclusions could not
  be read.
- **`pilots/paper_outcomes.py`:**
  - The SELECT adds `side, qty, entry_price, exit_price, partial_close`, each
    only when the column exists.
  - For main_pipeline, option contracts are dropped and reported in the new
    `option_contracts_dropped` field. Exclusions are per round trip, and the
    `excluded` count is now in round trips.
  - Every strategy's rows go through `merge_round_trips`, sleeves included
    (they write partial closes the same way).
  - The fallback is the old per-row rule: if the round-trip rule or the merge
    cannot run, the payload is never empty.
- **`observability/trade_postmortem.py`:**
  - The trade list still shows each close.
  - Exclusion reasons are per round trip (`exclusion_reasons`), and main_pipeline
    option contracts are excluded (`OPTION_EXCLUSION`).
  - `aggregate()` collapses each round trip into one row: summed P&L, P&L % over
    the whole entry notional, the merged ledger pct, and the last close's view.
  - The new `n_round_trips_in_scope` sits beside `n_closed_trades_in_scope`.
  - `entries_same_day` counts an entry once. Before, a 3-slice exit counted its
    entry three times, and a partially closed, still-open position counted twice.
- **`pilots/experiments.py`:**
  - The detail applies exclusions per round trip; an unreadable list is still
    disclosed (`EXCLUSIONS_UNREADABLE`).
  - The dead `_is_excluded` wrapper is removed.
  - `BASIS_NOTE` (and the mock fixture) now says counts are round trips.
- **`main_orchestrator.py`:**
  - The exclusion frame skips option rows (`AND NOT (symbol LIKE '% %' AND
    symbol LIKE '%$%')`).
  - `n_closed = await asyncio.to_thread(_model_paper_closed_count)`; a raise
    still fails closed (no probe).
  - The count uses the shared read-only engine and releases the store in
    `finally`. The body moved to `_model_paper_closed_count_from(store)`.

**Traced, not changed:** `execution/rule_study_read.py::_load_closed_trades` /
`_load_real_closes`. These feed the pre-registered S2 agreement read, which
matches shadow legs to real closes; changing a frozen study's input is the
operator's call. `pilots/strategy_report_card.py` also counts rows per Pilot,
but it is a Pilot-catalog view with no main_pipeline row and no freeze tie-in.
It is left for a separate change.

## Behavior and defaults

- **Defaults changed:** none. **Real-money effect:** none, since
  `paper_outcomes` / post-mortem / Experiments are read paths.
- **Paper effect:** the dynamic signal weights' per-cycle paper input
  (`_default_paper_loader` -> `compute_paper_outcomes`) now sees each module
  sleeve's round trips instead of close rows. The sleeve expectancy is then
  weighted per trade rather than per fill, which is the intended unit. It only
  differs where a sleeve has partial closes.
- The probe gate's number is unchanged except in the latent option case.

## Verification

- **New `tests/test_round_trip_count_readers.py`** (20 tests): all 20 fail on
  `origin/main`'s code and pass on the fix. It covers:
  - the 3-slice exit counting as 1 trade (pipeline and sleeve);
  - the win rate weighting a round trip once;
  - exclusion of the round trip;
  - option drops;
  - 12 randomized ledgers where freeze == probe gate == paper_outcomes,
    including excluded option contracts;
  - the probe gate subtracting an option once;
  - the post-mortem aggregate, its % basis and the entry-day clump;
  - the post-mortem round-trip and option exclusion;
  - the Experiments detail exclusion.
- **New `tests/test_execute_broker_orders.py::test_probe_closed_trade_count_runs_off_the_event_loop`:**
  fails on the old code, passes now.
- **Two existing tests updated to the new seams:**
  - the hand-written store fake takes `shared_engine` and has `release()`;
  - the unreadable-exclusions test patches `excluded_round_trip_flags`.
  - The webapp caption assertion follows the new basis note.
- **Every test file importing a changed module** (105 files, plus the pilots
  import guard and the timeout guard): 3,425 passed, 0 failed.
- **`make local-ci ARGS="--profile quick"`:** see the PR body.
