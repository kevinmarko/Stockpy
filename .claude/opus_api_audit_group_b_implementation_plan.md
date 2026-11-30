# Audit Group B: pipeline / validation / lab / signals fixes

Source: 14 confirmed findings of an automated code audit (f0130 f0504 f0733 f0729 f0180 f0560
f0812 f0458 f0080 f0170 f0189 f0323 f0209 f0210). Each was re-verified against current code,
given a regression test written first (fails on the old code), then a minimal fix. Finite,
normal inputs give the same results as before.

| Finding | File | Change |
|---|---|---|
| f0130 | `pipeline/production_steps.py` | missing/column-less history frame is "no history" (None), not a KeyError that aborts ForecastingStep |
| f0504 | `scripts/lab_sleeve_build.py` | unreadable lab ledger on the positions read: error event, no marks (replay unaffected) |
| f0733 | `validation/metrics.py` | multi-trial path with < 2 finite OOS Sharpes is excluded from PBO; single-trial convention left (policy decision, see walkthrough) |
| f0729 | `validation/purged_cv.py` | missing t1 treated as ending at the last observable time (always purged) |
| f0180 | `strategy_engine.py` | Robinhood advice built from the bare signal (text only) |
| f0560 | `volatility/garch.py` | nonzero `convergence_flag` takes the 20-day historical fallback |
| f0812 | `validation/covariate_drift.py` | < 2 PSI buckets is NaN, not 0 |
| f0458 | `validation/lab_quality.py` | negative debt/equity is missing leverage (lab L3 quality arm) |
| f0080 | `evaluation_engine.py` | per-symbol trade-row parsing in a try; bad row leaves NaN |
| f0170 | `allocators/dual_momentum.py` | `cumprod(skipna=False)` |
| f0189 | `pilots/simulation.py` | redistribute only uncovered exposure; cash share stays 0% return |
| f0323 | `signals/pairs_trading.py` | entry gated by ADF and stop; stop-out waits for the entry band (`_pairs_positions`) |
| f0209 | `signals/news_catalyst.py` | scorer-tagged cache key; lexicon fallbacks never persisted |
| f0210 | `signals/news_catalyst.py` | social half of the blend gets the earnings-proximity multiplier (live and archive) |

Documentation step: `docs/signals/pairs_trading.md`, `docs/signals/news_catalyst.md`,
`docs/VALIDATION_STRATEGY_FIX_LOG.md` (PBO, purged CV, PSI), `docs/experiments/l3_quality.md`
(append-only dated note), and one dated bullet each in `docs/architecture/{signal-engines,
validation-and-signals,simulation-eval-reporting,observability-and-apis,execution,
orchestration-entrypoints}.md`.

Verification: every test file importing a changed module, then
`scripts/local_ci.py --profile quick`. No validations re-run.
