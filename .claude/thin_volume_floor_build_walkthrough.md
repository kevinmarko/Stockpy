# Walkthrough: $1M minimum dollar volume in long-list backtests (2026-12-28)

**Rule.** `validation/liquidity_floor.py::dollar_volume_eligibility`: true on date d when the median of as-traded close x
volume over the 20 sessions ending d (15 measured at least) is at least $1M. The adapters already shift weights by one
session, so a decision at d's close earns from d+1: no lookahead.

**Wiring.** An adapter with a keyword-only `dollar_volume` argument gets it from `_validate_single_strategy`. Volume is
read through `_read_store_bars` (one admitted job, then offline; the same fail-closed rules as prices). It is a separate
function from `_fetch_fmp_ohlcv_batch` so an offline stand-in for the adjusted series cannot answer for the as-traded one.

**Where the mask goes.** Before the ranking or weighting step: momentum ranks, relative-strength membership, the low-vol
and size factors before their z-score, inverse-vol weights, forecast scores.

**Different from the plan.** The plan named signal replay and `lgbm_ranker` as candidates. They are not changed: they use
the 100-name S&P tier and need changes in separate engines. The four whole-S&P-500 books are changed because some members
traded under $1M in older years. Skew and kurtosis are not added to the report here.

**Cost.** The first real run downloads as-traded bars for every name on those lists, inside the admitted FMP job.

**Result.** Forecast direction PASS to FAIL; cross-sectional momentum FAIL to PASS (borderline, PBO 0.467); the other
three unchanged. A floor-off control at the new commit matched the earlier full run exactly.
