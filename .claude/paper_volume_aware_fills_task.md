# Paper volume-aware fills — task tracker

- [x] Read CLAUDE.md, audit findings (verdicts 3/4, P3/P4), cost model, broker, store, callers
- [x] Verify FMP field availability (quote vs profile vs aftermarket sizes)
- [x] Cost model: impact term + unknown_cap_tier parameter
- [x] execution/paper_liquidity.py (ADV, sigma, profile market cap; cached)
- [x] Settings: PAPER_FILL_MAX_ADV_PARTICIPATION, PAPER_EXT_MAX_ADV_PARTICIPATION, PAPER_FILL_MARKET_IMPACT_ENABLED
- [x] Store: ordered_qty, PARTIALLY_FILLED terminal for idempotency
- [x] Broker: cap + partial fill, impact inputs, cap fallback to profile then mid tier
- [x] conftest stub + process-cache registry
- [x] Tests
- [x] Before/after fixture (paper) + harness before/after
- [x] Docs: execution.md, known_issues, HOW_TO_GUIDE, settings artifacts
- [x] Targeted tests + local_ci quick
- [x] Walkthrough, commit, push, draft PR
