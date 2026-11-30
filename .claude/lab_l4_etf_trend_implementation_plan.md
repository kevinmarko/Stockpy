# Lab L4: ETF trend vs 60/40, implementation plan

Branch `lab-l4-etf-trend`. The operator approved building L4 on 2026-11-30 (the study was
"proposed; new Pilot, needs operator OK"). Spec: `docs/experiments/l4_etf_trend.md`; shared rules:
`docs/experiments/lab_README.md`. Goal: L4 goes through the same lab gate as L1/L3/L5/L6 (frozen read
by the nightly scheduler, `gate_basis == LAB_GATE_BASIS`, Holm m = 8, guard B input) and, if both
arms pass, trades as two lab sleeves.

A concurrent branch (`lab-pr4-l7-l8-books`) edits the same shared files for L7/L8, so every shared
file gets an appended, separately delimited `# --- L4 ... # --- end L4` block instead of edits to
existing tuples or dicts.

## Steps

1. **Register L4** (`execution/lab_registry.py`): `STATUS_REGISTERED`, registered on 2026-11-30,
   `paper_condition` "if both arms pass the gate" (lab_README "six places" item 1), no operator-OK
   reason any more. Dates stay 2027-01-04 / 2027-04-01 / 2028-01-03: the read is frozen on the first
   scheduler pass after merge (December 2026), before `PAPER_LAB_START_DATE`, so
   `lab_eligibility.group_start` gives 2027-01-04; a later read moves them by `DATES_MOVE_RULE`.
2. **Books** (`validation/lab_etf_trend.py`, new): pure pandas. `total_return` (252 sessions,
   adjusted closes), 60-session volatility (`lab_price_books.trailing_vol(60, 60)`),
   `inverse_vol_slots`, `trend_weights` (strictly beats BIL, tie to BIL), `l4_schedules` (monthly,
   both arms from the first complete month-end; gaps counted, never filled), `coverage`,
   `build_l4_books` (`lab_books.simulate_book`, `TieredCostModel`), `worst_spy_months`
   (exploratory).
3. **Runner** (`scripts/lab_backtest.py`): appended L4 block in `STUDIES`/`STUDY_FILES`/
   `DEFAULT_STARTS`/`COVERAGE_STUDIES`; `--etf-bars-cache`; `run_l4` (coverage pass; read with
   `compare`, `gate_book` on `trend` and `sixty_forty`, guard B's `e_t_vs_equal_weight` on the stock
   bars; exploratory SPY-worst-months and correlation with the equal-weight book); `l4_coverage_lines`.
4. **Scheduler** (`scripts/lab_scheduler.py`): `GROUP_ORDER += ("l4",)`, stock bars from the shared
   `from2005` cache, ETF bars in `l4_etf_bars_<end>.pkl` via `EXTRA_CACHES`.
5. **Eligibility** (`execution/lab_eligibility.py`): `LIVE_GROUPS += ("l4_etf_trend",)`; the random
   control is triggered only by a stock group's decision (`RANDOM_SERVES`).
6. **Sleeves**: `scripts/lab_sleeve_build.py` family `l4` (its own ETF symbols and cache, the same
   `l4_schedules`), both arms in `ARMS`; `execution/lab_sleeves.py::CADENCE` monthly for both.
7. **Tests**: `tests/test_lab_etf_trend.py` (rules, known answers, gaps, costs, lookahead
   perturbation with a mutation check), `tests/test_lab_backtest_l4.py` (runner, gate, guard input,
   freeze -> eligibility), `tests/test_lab_sleeve_build_l4.py` (parity, lookahead, placeholder, shared
   cache name, builder pass). Pins updated: registry, eligibility, scheduler trigger order, pilots
   experiments, webapp mock string.
8. **Documentation** (part of the deliverable): `docs/experiments/l4_etf_trend.md` (status line and
   the append-only 2026-11-30 note: OK, schedule, 18 choices), `docs/experiments/lab_README.md`
   (index row and a dated note), `docs/architecture/validation-and-signals.md` (lab section),
   `docs/architecture/testing.md`, these three `.claude/lab_l4_etf_trend_*` files. CLAUDE.md does not
   change (no rule, command or top-level fact changes).

## Not built (follow-up)

- A `STRATEGY_REGISTRY` adapter `etf_trend` and a Pilots catalog entry: promotion steps after an
  adoption, not what the lab's gate needs (the lab gate never writes the validation history).
- No new webapp screen: the Experiments screen already lists L4's two arms from the registry.

## Defaults changed

None of the settings. Paper behavior: once merged, the lab scheduler freezes L4's coverage and read,
and if both arms pass the gate, two more lab sleeves trade on the separate lab ledger from
2027-01-04 (cash already in the $75,000 of the $100,000 lab ledger). No real money, no Robinhood.
