# Agentic review findings fixes — task tracker

- [x] Shared unknown-sector rule (`UNKNOWN_SECTOR_NAMES`, queue_builder imports it)
- [x] Preflight: worst-case count of unknown-sector exposure → `sector_unavailable`
- [x] Preflight: open resting BUYs + pending BUY approvals count toward the sector
- [x] Preflight: crossed quote → `spread_unavailable`
- [x] Preflight: `IntentVerdict.quote_price`
- [x] Review: slippage vs `quote_price`, no padded-limit fallback
- [x] Review: fills matched by order identity (`match_fills`, `order_refs_from_mcp`)
- [x] Review: latency states (auto_approved in, expired separate)
- [x] Review: hit rate mark-to-review-time, `sufficient_sample`, `n_unfilled`
- [x] Risk manager + unattended cycle fetch all open orders
- [x] Tests (preflight, review, queue_builder, daemon agentic queue)
- [x] Docs (execution.md, agent prompts, walkthroughs)
- [x] Targeted suites green (744 passed); `make local-ci` result in the PR
