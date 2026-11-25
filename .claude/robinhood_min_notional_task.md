# Task: optional $100 minimum per real-money Robinhood BUY (2026-11-25)

Plan: `.claude/robinhood_min_notional_implementation_plan.md` (operator-approved 2026-11-25).

- [x] `settings.ROBINHOOD_MIN_NOTIONAL_PER_ORDER` (default 0 = off, `ge=0`), in `ALLOWED_KEYS` and `DANGEROUS_KEYS`
- [x] `execution/queue_builder.py`: drop unsized BUY first, then floor, then cap (cap wins); provenance only when applied
- [x] `tests/test_queue_min_notional.py`
- [x] Settings census + liveness artifacts regenerated (`live_safe`)
- [x] Docs: `docs/architecture/execution.md`, `GO_LIVE_CHECKLIST.md`, `RUNBOOK.md`, `HOW_TO_GUIDE.md`
- [x] Full `make local-ci` (real-money queue sizing + `DANGEROUS_KEYS`, per the tiered gate)
- [ ] Operator: set cap 500 / min 100 only when going live (cap stays 50, floor off until the studies finish)
