# Paper heat "account equity unknown": walkthrough

## Diagnosis
- `_paper_account_equity()` (`pipeline/production_steps.py`) on a daemon-shaped paper book
  (starting cash; `main_pipeline` AAPL/MSFT; `spy_timing/v1` SPY; `module/momentum` NVDA;
  `module/random_control` TSLA short; quotes only for AAPL and SPY, so the rest are marked at cost)
  returned the exact ledger equity. `evaluate_portfolio` then measured heat, with no warning.
- The counted line is logged by `EvaluationEngine._heat_limit_breached` for any frame with held
  rows and no equity. A second caller exists: `RetrospectiveComposer._evaluate_trade_excursion`
  evaluates one closed trade's excursion with no `account_equity`, so it logged the warning once per
  trade (the batch default is `limit=100`, on the Pilots API retrospective and insights endpoints).
  Confirmed by test.
- Ruled out for the cycle: non-finite marks (filtered at the quote seam), a filter (none),
  "before populated" (nothing held, so heat is 0.0 and no warning), and an unreadable ledger
  (that logs a different line). Not checkable offline: a really non-positive live equity. That
  branch was silent and now logs the value.

## Change
- `evaluation_engine.py`: new `assess_portfolio_heat: bool = True` on `evaluate_portfolio`. When it
  is False: `Portfolio_Heat` is NaN, there is no halt and nothing is logged.
- `pilots/retrospective_composer.py`: passes `assess_portfolio_heat=False`.
- `pipeline/production_steps.py::_paper_account_equity`: still returns None, and now warns with the
  value.

## Real-money check
`engine/advisory.py:1344` reads `Action Signal` from `StrategyEngine.evaluate_security`'s own
output. `AgenticQueueStep` reads `ctx.recommendations`. `execution/queue_builder.py` has no
reference. None of them reads dashboard_df's heat-halted signal, and the daemon-cycle halt is
unchanged anyway.

## Operator follow-up
See "Still unverified" in `docs/known_issues/paper_heat_account_equity_unknown_2026_11.md`.
