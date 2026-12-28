# Kelly lower bound was too low, often zero, for a good record with few losses (2026-12)

**Status:** Fixed (2026-12-28, branch PR "Kelly: size a good record with rare losses"). Severity 2 (wrong
position size). Feeds main_pipeline's paper sizing and the advisory sizing behind the Robinhood queue.

## What was wrong

Production Kelly sizes from the 5th percentile of 1,000 resamples of the closed trades
(`sizing/kelly.py::bootstrap_kelly_confidence`). A resample that drew no losing trade has no payoff ratio, so its
Kelly was NaN and was recorded as **0**, the worst possible score for the luckiest draw. The chance of such a draw
is `(1 - losses/n)^n`: about 4% with 3 losses in 30, 13% with 2, 36% with 1. Once it passes 5%, the 5th percentile
is 0 whatever the edge. Below 5% the zeros still occupy the bottom of the distribution and push the percentile down.

Half-Kelly, cap 0.20, 30 trades of +5% / -3%:

| Wins | Losses | Before | After |
|---|---|---|---|
| 18 | 12 | 0.0733 | 0.0733 |
| 22 | 8 | 0.1800 | 0.1800 |
| 25 | 5 | 0.2000 | 0.2000 |
| 27 | 3 | 0.2000 | 0.2000 |
| 28 | 2 | **0.0000** | 0.2000 |
| 29 | 1 | **0.0000** | 0.2000 |

So a better record got a smaller size. Records with three losses were undersized too:

| Record | Before | After |
|---|---|---|
| 30 trades, 3 losses, +3% / -8% | 0.0722 | 0.1333 |
| 30 trades, 3 losses, +2% / -6% | 0.0333 | 0.1000 |
| 100 trades, 3 losses, +2% / -10% | 0.0000 | 0.2000 |

## Fix

Kelly has a limit there: `f* = p - (1 - p) / b` tends to `p` as the average loss tends to 0. A resample with wins
and no loss (or an average loss below 1e-12) now scores `min(cap, fraction * p)`; a resample with no win scores 0, as
before. `validation/cluster_bootstrap.py::_kelly_from_sums`, the report that promises the same percentiles, follows
the same rule.

Unchanged:
- **A whole record without a loss** still gives no Kelly estimate: `aggregate_kelly_lower_bound` returns NaN
  (`aggregate_kelly_undefined_payoff`) and the volatility-target fallback sizes the trade. No losses seen yet is not
  evidence of an edge.
- **Records whose resamples all hold a loss** give bit-identical numbers.
- **A record with one ruinous loss** (29 wins of 1%, one loss of 50%) is still 0: most resamples hold the loss, and
  the no-loss draws sit at the top of the distribution, not at the 5th percentile.
- The caps: `KELLY_CAP`, `MAX_POSITION_WEIGHT`, `MAX_PORTFOLIO_GROSS`, and 5% per position on the advisory path.

## What stays true

With so few losses the size of a future loss is hardly measured, and no resampling can invent it. The caps are
what bounds that risk, not the percentile.

A minimum-loss rule ("no estimate below 3 losses") was considered and rejected. "No estimate" does not mean no
position: with 30+ trades it falls back to `min(target vol / vol, KELLY_CAP)`, which is 0.20 for a stock at 50%
volatility or less. That would size 28 wins of 1% and 2 losses of 20% (a losing record, 0 today) at 0.20. For the same
reason a record with no loss at all already sizes at up to 0.20 through that fallback; this fix does not change it.

Defaults changed: none. Paper sizes and the
advisory sizes behind the Robinhood queue rise whenever some resamples hold no loss, which matters up to about
three losses in the sample; with more, such draws are too rare to move the percentile noticeably.

Tests: `tests/test_kelly_rare_losses_2026_12.py`.
