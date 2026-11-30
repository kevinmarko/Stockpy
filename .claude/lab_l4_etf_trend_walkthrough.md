# Lab L4: ETF trend vs 60/40, walkthrough

Branch `lab-l4-etf-trend`. Plan: `.claude/lab_l4_etf_trend_implementation_plan.md`. The operator
approved L4 on 2026-11-30; the approval and every choice the study file left open are the
append-only 2026-11-30 note in `docs/experiments/l4_etf_trend.md` (18 items). No L4 data was read.

## What was built

- `validation/lab_etf_trend.py` (new): the ten ETFs, `L4Params` (252-session total return,
  60-session volatility, 60/40 SPY/IEF), `total_return`, `inverse_vol_slots`, `trend_weights`,
  `l4_inputs`, `l4_schedules` (both arms monthly from the first complete month-end; a gap is
  counted, never filled), `coverage`, `build_l4_books` (`lab_books.simulate_book`, net of
  `TieredCostModel`), `worst_spy_months` (exploratory).
- `scripts/lab_backtest.py`: an appended `# --- L4` block registers `l4` in `STUDIES`,
  `STUDY_FILES`, `DEFAULT_STARTS` (2005-01-01) and `COVERAGE_STUDIES`; `--etf-bars-cache`;
  `run_l4` (coverage pass; read: `compare` for d_t and the 2015-on check, `gate_book` on `trend`
  and `sixty_forty`, guard B's `e_t_vs_equal_weight` on the stock bars' equal-weight book,
  exploratory SPY-worst-months and the correlation with that book; refuses ETF and stock bars that
  end on different days); `l4_coverage_lines`; a dispatch branch in `main`.
- `scripts/lab_scheduler.py`: `GROUP_ORDER += ("l4",)`, stock bars from the shared `from2005`
  cache, ETF bars in `l4_etf_bars_<end>.pkl`.
- `execution/lab_registry.py`: L4 registered 2026-11-30, paper condition "if both arms pass the
  gate", dates unchanged.
- `execution/lab_eligibility.py`: `LIVE_GROUPS += ("l4_etf_trend",)`; only a stock group's decision
  may trigger the random control's.
- `scripts/lab_sleeve_build.py`: family `l4` (its own ETF symbols and cache; `l4_schedules` on
  SPY's calendar plus the next-session placeholder), both arms in `ARMS`, rehearsal includes it.
  `execution/lab_sleeves.py::CADENCE`: both arms monthly.
- Docs: the study file (status line and the dated note), lab_README (index row and a dated note),
  `docs/architecture/validation-and-signals.md`, `docs/architecture/testing.md`. Webapp mock: L4's
  status reason now mirrors the live one.

## How to run the real backtest (Mac; no FMP here)

The registered path is the nightly lab scheduler (`com.investyo.lab-scheduler`, Tuesday to Saturday
02:30). After this merges and `Stockpy-live` is pulled, its next pass freezes L4's coverage, then its
read, then L9's window for L4 and the guard log, and writes a draft note
`OUTPUT_DIR/lab_studies/l4_etf_trend_note.md`. It needs L9's coverage frozen first (it is frozen in
the same pass if missing). To see what it would do: `.venv/bin/python scripts/lab_scheduler.py
--dry-run`.

A look that computes no return: `.venv/bin/python -m scripts.lab_backtest --study l4
--coverage-only --etf-bars-cache ~/lab_l4_etf_bars.pkl --bars-cache ~/lab_from2005_bars.pkl`.

The gate is decided by the frozen read `OUTPUT_DIR/lab_studies/l4_etf_trend_backtest.json`:
`gate.trend` and `gate.sixty_forty` each with `deployable: true`, `gate_basis` equal to
`LAB_GATE_BASIS` and no `error` (terminal: "Gate trend: PASS ..." and "Gate sixty_forty: PASS
..."). Then `lab_sleeves/eligibility/l4_etf_trend.json` says `trades: true` from 2027-01-04.
`primary_read.d_t.p_better < 0.05`, Holm and guard B are adoption inputs, not paper conditions.

Runtime: L4's own work is seconds (on 2005 to 2026 synthetic bars: books 0.2 s, both gate runs
about 2.5 s, the bootstrap 0.3 s). The run's time is the stock bars and the monthly universe for
guard B's equal-weight book: a cache hit on the scheduler pass (the same `from2005` file L1, L5 and
L6 use that night), otherwise the same fetch as an L1 run. The uncached time was not measured here.

## Verification

- Targeted: every test file importing a changed module (30 files, the three new ones included),
  `pytest -q -n 4 -m "not network"`: 929 passed, 0 failed.
- `scripts/local_ci.py --profile quick` (2026-11-30, dirty worktree on `ff435bb0`): lint PASS,
  webapp-typecheck PASS, webapp-test PASS, webapp-build PASS, bandit PASS, ml-audit and
  ml-lookahead SKIPPED (no watched path changed). All selected steps passed.
- Lookahead: `tests/test_lab_etf_trend.py` shocks every price from a fill day on and finds every
  earlier target and return bit-identical; planting a one-day peek in either input makes the same
  check fail. `tests/test_lab_sleeve_build_l4.py` does the same for the live targets.

## Operator questions

1. Guard B for an ETF group. As signed off, guard B binds L4: the trend arm's e_t against the
   stock universe's equal-weight book must beat L9's 90th percentile of random stock strategies.
   A long-only ETF trend book with bonds, gold and T-bills will probably earn less than an
   all-stock book over 2008 to 2026 whatever its edge over 60/40, so guard B may block L4's
   adoption by construction. Built as signed off; the question is whether to keep it for L4.
2. Data gaps hold the read. Any month after the start where an ETF lacks an input (one missing
   close keeps an ETF out for about three month-ends) holds the scheduler's read until
   `--release-short l4`. The renormalize-or-skip rule (item 8) only matters if that happens.
3. L9's benchmark read now waits for L4's read too (it is frozen after every group in the
   scheduler's order), so a held L4 coverage also holds L9's read.

## Follow-up (not built)

- `STRATEGY_REGISTRY` adapter `etf_trend` and a Pilots catalog entry: promotion steps after an
  adoption (the study file's "phase 1 would add" line, item 18 of the note).
- `execution/lab_eligibility.py`'s comment above `LIVE_GROUPS` still says L4 has no code; left
  untouched to keep this branch clear of the concurrent L7/L8 branch's edits there.
