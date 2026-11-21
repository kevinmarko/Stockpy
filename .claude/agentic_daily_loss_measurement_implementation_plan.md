# Agentic daily-loss measurement: implementation plan

Finding: the measurement already exists. `execution/agentic_preflight.py::daily_pnl` (PR #1156)
measures the Agentic account's day P&L and vetoes BUYs (`daily_loss_limit`, `daily_loss_unavailable`);
tests in `tests/test_agentic_preflight_review_fixes_2026_11_18.py`. Only the docs were stale.
Scope: docs only (known_issues README row, the write-up bullet, safety framework note). No code,
order, gate or sizing change; no Robinhood tools called. Docs updated: the three files above.
