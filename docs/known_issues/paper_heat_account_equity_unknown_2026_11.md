# "Portfolio heat unmeasured (NaN; account equity unknown)" on every cycle (2026-11)

**Status:** Fixed in code (2026-11-25, branch `paper-heat-account-equity-unknown`). One
root cause was confirmed offline. Whether it explains all 827 log lines needs the operator's
live log (see "Still unverified").

## Symptom

The daemon log had 827 `Portfolio heat unmeasured this cycle (NaN; account equity unknown);
no measured book to apply the heat-limit halt to.` warnings over 2026-11-21..25. That reads as
"every cycle", which would mean `MAX_PORTFOLIO_HEAT` never applied on paper (backlog A1,
`.claude/improvement_backlog_2026_11.md`).

## Root cause (confirmed)

`EvaluationEngine._heat_limit_breached` logs that line whenever it gets a frame with held
rows and no account equity. It has **two** callers:

1. `StrategyEvalStep` (the daemon cycle), which passes `account_equity=_paper_account_equity()`;
2. `pilots/retrospective_composer.py::RetrospectiveComposer._evaluate_trade_excursion`, which
   calls `evaluate_portfolio` on a **one-row frame for a single closed trade** (for MAE/MFE/Edge
   Ratio/slippage only), with `position_size` set and no `account_equity`.

Caller 2 logged the cycle-level warning once per composed trade. The Pilots API retrospective
and insights endpoints compose up to `limit=100` trades per request, so each request could add
up to 100 lines. Reproduced in
`tests/test_paper_heat_account_equity_unknown.py::test_retrospective_excursion_does_not_log_cycle_heat_warning`.
The line is identical in both cases, so a grep of the daemon log cannot tell them apart.

## What was ruled out for the daemon cycle (offline)

A test paper store set up like a daemon's book (starting cash; `main_pipeline` positions;
`spy_timing/*` and `module/*` sleeve positions; a short; some names with a live quote, the
rest marked at cost) gives `_paper_account_equity()` its exact ledger equity, and the cycle
measures heat with no warning
(`test_daemon_shaped_paper_book_yields_real_equity_and_measured_heat`). Checked branch by branch:

- **Non-finite mark:** ruled out. `_fetch_stock_prices` drops any non-positive or non-finite
  quote, and an unquoted position is valued at `avg_entry_price`.
- **Unreadable ledger:** this logs its own, different warning (`Paper account equity
  unreadable ...`), not the counted line.
- **Wrong account/strategy filter:** ruled out. `get_account()` has no filter: whole-account
  cash plus every open position, the same denominator the order-time risk gate uses.
- **Called before the store is populated:** on a missing table, `get_account()` returns 0, so
  the result is None. But nothing is held then, so heat is a measured 0.0 and no warning fires.
- **Non-positive total:** possible only if the paper account's equity is really at or below 0.
  It cannot be checked offline. This branch was **silent**; it now logs the value.

## Fix

- `EvaluationEngine.evaluate_portfolio(..., assess_portfolio_heat=True)`: the composer passes
  `False`. Heat and the halt are skipped for a frame that is not a book. `Portfolio_Heat` is NaN
  (not measured, never 0.0) and nothing is logged. The pipeline call keeps the default, so its
  halt is unchanged.
- `_paper_account_equity()` still returns None for a truly unknown equity (CONSTRAINT #4). It
  now logs `Paper account equity is <value> (not finite and positive) for portfolio heat; heat
  unmeasured.`, so that branch shows up in the log.

## Effect

- No decision changes. The composer's frame has no `Action Signal`, so its "halt" never
  rewrote anything, and the daemon-cycle halt is byte-identical.
- If the composer was the only source, the paper heat limit has **already** been applying
  each cycle, and this fix only removes misleading log noise. If a cycle-path cause also
  exists, the new log line names it.

## Still unverified (operator)

On the live machine, check whether the "account equity unknown" lines line up with Pilots API
retrospective requests, not with `StrategyEvalStep`. After this change, any line that remains
comes from the cycle and appears next to a `Paper account equity ...` line that names the
cause. Also check whether `Portfolio_Heat` in `state_snapshot.json` / the dashboard is non-null.
If it is, heat was being measured on the cycle.
