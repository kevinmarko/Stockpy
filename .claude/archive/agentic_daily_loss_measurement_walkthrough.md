# Agentic daily-loss measurement: walkthrough

Verified by reading `execution/agentic_preflight.py` (`daily_pnl`, `_daily_pnl_detail`,
`MAX_DAILY_LOSS_PCT`, `DAILY_LOSS_LIMIT`/`DAILY_LOSS_UNAVAILABLE`); introduced in commit 86583e7d4
(#1156). Reviewer and cycle do not report it separately; not added (preflight already records
`limits["daily_pnl_source"]`). Edited the stale README row, the write-up's open bullet and the
safety framework note. Still unmeasured for the Agentic account: `max_correlation`.
Verification: docs-only; no code changed, no tests needed.
