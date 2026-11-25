# Paper lab L5-L9 registration: walkthrough

Docs only. Five new pre-registered lab groups plus one append-only note in
`docs/experiments/lab_README.md`. Nothing in L1-L4 was edited.

## What was added

| File | Group | Control chosen | Why that control |
|---|---|---|---|
| `l5_short_term_reversal.md` | Bottom 10% by 5-session return, weekly | shared `lab/control/equal_weight` | A weekly equal-weight book differs from the monthly one by a few bp of cost; sharing one arm saves cash and keeps reversal's turnover cost inside the treatment |
| `l6_low_volatility.md` | Lowest 20% by 252-session vol, 20/40 band, monthly | shared equal-weight | Same universe, no tilt. Warning written up front: d_t is a raw return difference and the low-vol anomaly is risk-adjusted, so L6 can fail d_t with a real anomaly |
| `l7_earnings_drift.md` | Top-20% positive surprises (trailing 63-session quintile), hold 60 sessions | all recent reporters, same entry/hold | Holds the earnings-announcement premium and event timing constant, so d_t isolates surprise size |
| `l8_value.md` | Top 20% E/P within each sector peer group, quarterly, 20/40 band | shared equal-weight | Same universe, no tilt; selection within sectors makes the book sector-neutral |
| `l9_random_lottery.md` | 20 seeded random price-signal strategies | (benchmark: e_t vs equal-weight) | Never adopted; gives the null distribution and "how many random rules pass the gate" |

L9's seed (2026112509), grammar and the 20 drawn strategies are listed in
the file, generated on 2026-11-25 before any run (Python 3.13.18
`random.Random`).

## Data findings (honest gaps)

- **L7 (FMP /earnings).** Read KO's full history (no prices). Rows reach
  1985, estimates from 1993, but: every pre-2025 row has the same
  `lastUpdated` 2025-04-25 (bulk rewrite, no revision history, so the
  estimate cannot be shown to be the pre-report consensus); many rows have
  estimate = actual for both EPS and revenue (filled-in estimates); pre-1993
  dates are quarter-ends; one revenue value is clearly wrong; no
  before/after-market flag. Rules fixed: drop double-exact-match rows, use
  rows from 1993 and not on quarter-end dates, enter one session after the
  event date, and set the backtest window by a coverage-only pass
  (first year from which every year has >= 80% name coverage, not before
  2005). Under 8 usable years: report, but no paper trading.
- **L8 (EDGAR).** Reuses L3's PIT path (`edgar_flow_ttm` net income by
  filed date, `extract_shares`, 400-day age limit, split scaling). Gaps:
  2010 start; multi-class share counts (unranked until summed); capex not in
  the SNEQR concepts (FCF yield exploratory only); IFRS filers without a
  `dei` share count; today's sector labels on old dates.
  `fundamentals_history.pe_ratio` deliberately not used (priced on filing
  day; daemon rows only since collection began).

## lab_README.md note (append-only)

Records the operator's 2026-11-25 decisions, adds the shared
`lab/control/equal_weight` arm, adds index rows, and PROPOSES (not in
force) a multiple-testing guard: Holm across the groups' backtest p-values
plus beating L9's 90th percentile. Arithmetic: 1 - 0.95^k = 18.5% (4),
22.6% (5), 33.7% (8), 37.0% (9), 64.2% (20); Holm's first threshold at m = 8
is 0.00625 (z 2.498), raising detectable Sharpe gains by a factor of 1.34.

Cash check: 15 possible paper arms x $5,000 = $75,000 ($65,000 without
L4), over the $50,000 ledger by $25,000. Options listed for the operator,
not decided.

## Verification

`.venv/bin/python -m pytest -q tests/test_lab_stats.py tests/test_rule_studies.py tests/test_claude_artifact_naming.py`
-> 62 passed. Every relative link in the changed docs resolves.
CLAUDE.md untouched, so `tests/test_agent_docs_sync.py` not needed.
