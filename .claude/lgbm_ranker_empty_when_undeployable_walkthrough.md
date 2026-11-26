# lgbm_ranker empty when undeployable (sweep P7) — walkthrough

**Ask (operator, this session):** "fix P7 so lgbm leaves the dict empty".

**Why it's safe.** `compute()` reads `lgbm_scores.get(ticker, 0.5)`. A placeholder 0.5 and a missing
key give the same output: score 0.0, confidence 1.0, "rank=0.500". So emptying the dict changes what
the context *claims*, not what anything *scores*. The fixture sha256 includes lgbm_ranker's per-ticker
output under the real `deployable: false` registry, and it is identical to main.

**What changed.**
- The four no-measurement branches (not deployable, no model, failed feature build, failed predict)
  return with the dict left `{}`.
- The predict branch filters to finite ranks, so the dict's keys are exactly `_measured_tickers`. Before,
  a NaN rank sat in the dict while `is_missing_input` already called it unmeasured; now the two agree.

**Consumers.** All pass the dict through or never touch its values; see the known-issues write-up.
`ml/forecast_backfill.py`'s comment that warned about the old fallback's keying is updated.
