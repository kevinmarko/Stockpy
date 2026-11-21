# Task: paper earnings blackout + run-up filter (Track 1)

- [x] Settings `PAPER_PIPELINE_EARNINGS_BLACKOUT_DAYS` (int 0..30) and `PAPER_PIPELINE_MAX_RUNUP_20D` (float 0..2), default 0; `ALLOWED_KEYS`, `DANGEROUS_KEYS`, `mock.ts`
- [x] `HistoricalStore.next_earnings_by_symbol` (strict: raises on a DB error; sentinel = checked, none listed)
- [x] `execution/paper_entry_rules.py` helpers + `main_orchestrator._execute_broker_orders` wiring (after cooldown, before the entry budget)
- [x] Replay: `VariantSpec.max_runup_20d`, `compute_runup_20d`, V0X / V3RX, `N_VARIANTS` 9, `EFFECTIVE_TRIALS` 14
- [x] Merge main's #1233 results; reword V0X / V3RX as a post-result addendum (not strictly pre-registered)
- [x] Earnings feed: failed fetch (and unusable non-empty payload) writes no "none listed" sentinel
- [x] Reviews: honesty-auditor (finding 1 fixed; 2-6 disclosed), api-parity-reviewer (no drift)
- [x] Targeted suites; new tests fail on the old source; #1224's golden order tests unchanged and green
- [x] Docs: RUNBOOK §3.19, execution.md, validation-and-signals.md, testing.md, regime_multiplier.md, fix log, known issue, PR C task
- [ ] `make local-ci --profile pr`, PR, merge
- [x] 9-variant replay run 2026-11-21 (V0X vs V0, V3RX vs V3R): neutral, inside noise. Decision (operator, 2026-11-21): `PAPER_PIPELINE_MAX_RUNUP_20D` stays 0. Detail: `docs/signals/regime_multiplier.md`.
- [x] Superseded 2026-11-21 (operator, "features ship on"): run-up default 0.10, blackout default 5.
- [ ] Earnings blackout (was: stays 0); measure forward on the ledger (shadow-log the shown next-earnings date, `fetched_at`, days to earnings and would-block flags at 2/5/7/10 per entry; not built yet).
