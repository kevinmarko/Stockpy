# Walkthrough: session-clustered trade statistics ("count independent bets, not trades")

Branch slug: `session-clustered-trade-stats` (2026-11-25). Reporting only; no trading behavior changed.

## Why

The paper track record (33 closed `main_pipeline` trades on the 2026-11-25 snapshot) came from only
5 entry sessions (8 / 1 / 15 / 8 / 1). Trades entered together share one day's market move and one
scoring pass, so their outcomes are correlated, and "n = 33" overstates what the sample knows. On the
live snapshot the session-resampled variance of the mean return was about 1.9x the trade-resampled
one (design effect ~1.9, effective n ~17).

## What changed

- `validation/cluster_bootstrap.py` (new, pure numpy, no production caller):
  `cluster_bootstrap_stats(returns, clusters, ...)`. Both bootstraps resample rows of per-unit
  aggregates `[n, n_win, sum_win, n_loss, sum_loss, sum_ret]` (a trade, or a whole session), drawn in
  chunks with `rng.integers(0, G, (m, G))`, which is the same random stream as sequential
  `rng.choice` calls. That is why, with one trade per cluster and seed 42, the iid Kelly
  percentiles equal `sizing/kelly.py::bootstrap_kelly_confidence` (pinned by a test). Each
  resample's Kelly uses the production conventions (breakeven counts in n and is not a loss; an
  undefined payoff ratio scores 0.0) and `fractional_kelly`, called once per distinct `(p, b)`; the
  `b < 1e-12` branch is short-circuited to its own 0.0 so it does not log thousands of warnings.
- `scripts/feature_freeze_status.py`: `independence_stats()` / `format_independence()`, wired into
  `build_quality` as `quality.independence` (its own try/except: a failure is `{"error": ...}`), the
  text report prints an "Independent bets" section in the quality output, and a `--bootstraps N`
  flag (default 10,000). The Kelly knobs come from `settings.KELLY_FRACTION` / `KELLY_CAP`. Exit
  codes and the gate are unchanged. `collect_status()` (also used by `GET /readiness`) gets an
  `n_bootstraps` keyword with the same default; the block costs ~0.15 s.
- Docs: `docs/RUNBOOK.md` §3.16 ("Independent bets", with the why), `docs/architecture/validation-and-signals.md`,
  `docs/architecture/testing.md`.

## Honesty

- Fewer than 2 sessions: the session interval, design effect and session Kelly are `None` with a reason.
- Fewer than 10 sessions: a note says the cluster bootstrap is itself unreliable (few-cluster problem).
- A trade with no measurable return or no entry time is dropped and counted (`n_without_return_or_session`).
- No losing trade: Kelly is `None` with "payoff ratio undefined", as production does.
- The Kelly figures are diagnostic: this report uses all counted `paper_closed_trades` rows, while
  production Kelly reads the transactions ledger since `KELLY_SAMPLE_START_DATE` (last 100 trades);
  the JSON says so in `kelly.basis`.

## Example (live-shaped synthetic fixture, 5 sessions, shared session shocks)

```
Independent bets (33 closed trades with a return; 0 without a return or entry time; B=10000, seed 42)
  Entry sessions: 5 distinct; trades per session: 2026-09-30=8, 2026-10-01=1, 2026-10-09=15, 2026-11-02=8, 2026-11-24=1
  Largest session 45% of trades; top 3 sessions 94%
  Mean trade return -6.28%; 95% CI resampling trades (-7.3%, -5.3%); resampling sessions (-10.0%, -4.6%)
  Design effect 7.51 -> effective n 4.4 of 33
  Bootstrap Kelly 5th pct (diagnostic, fraction 0.5, cap 0.2): resampling trades 0.0000, resampling sessions 0.0000; point 0.0000
  Note: only 5 clusters (< 10): the cluster bootstrap itself is unreliable (...)
```

## Verification

`pytest tests/test_cluster_bootstrap.py tests/test_feature_freeze_status.py tests/test_pilots_readiness.py`
-> 79 passed. `ruff --select=F821,F822,F823,E9,F401,F841` clean on the changed files.
