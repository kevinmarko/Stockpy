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

## Second pass (2026-11-30): rebase, operator decisions, review fixes

Registered by the second 2026-11-30 note in `docs/experiments/l4_etf_trend.md` and a lab_README
note, before any L4 data is read. No L4 read exists; nothing was run against FMP.

**Rebase onto `origin/main`** (#1561's `_REGISTERED_*` constants, #1572's scoreboard, #1573,
#1574). Two conflicts: `execution/lab_registry.py` (main's L4 entry was "proposed" with the
operator-OK reason and `_REGISTERED_*` dates; this branch had "registered" with `_PAPER_START`
names that main renamed). Resolved to: registered 2026-11-30, "if both arms pass the gate", no
operator-OK reason, `_REGISTERED_START/_FIDELITY/_EDGE`. `docs/experiments/lab_README.md`: both
2026-11-30 notes kept in date order (main's lab-start note, then the L4 approval note). After the
rebase, `tests/test_pilots_lab_scoreboard.py` and the scoreboard mock still showed L4 as proposed;
both now show the registered row.

**Decision 2, the control.** `sixty_forty` = 60/40 × scale + BIL × (1 − scale), scale = min(1,
vol(trend's new book) / vol(60/40)); vol = sample sd (ddof 1) of the book's last 60 daily log
returns `log(1 + Σ w_i r_i)`, adjusted closes up to the signal day, all 61 closes of every weighted
name required. Unmeasurable: no fill for any book, counted short. The paper sleeve trades it too.
The unscaled 60/40 is `sixty_forty_raw` (backtest only; `secondary_read_raw_sixty_forty`).

**Decision 1, guard B.** R01..R20 fill on trend's fill days with trend's slots; each ETF with a
slot is in with p = trend's in-share for it over the read's traded months; seeds = first 8 bytes of
sha256("lab/l4_etf_trend/trend|l4 random in/out rule|k"), nine uniforms per traded month in
RISK_ETFS order. Each rule's d_t against the same risk-matched control
(`lab_lottery.window_stats`); pass = strictly above `np.percentile(20 values, 90)` (L9's bar: at
least 18 beaten, 18 alone not always enough). Fewer than 20 measurable fails closed.

**Decision 3, start.** `group_start(..., group)` returns the first NYSE session after the read for
`DAY_AFTER_FREEZE_GROUPS` (L4); the record adds `first_fill`, `fidelity_read`, `edge_read` (registered
reads + (first fill − 2027-01-04)). A December 2026 freeze: start e.g. 2026-12-03, first fill
2027-01-04, reads unchanged, so the registry and the scoreboard keep 2027-01-04 / 2027-04-01 /
2028-01-03.

**Review findings** (`stockpy_api_audit/labreview/findings_l4.md`):
- lr001 fixed (tests): synthetic as-traded bars now lose a time-varying distribution; builder and
  runner tests pin adjusted closes for signals, non-vacuously.
- lr002 fixed (test): the runner prices trades at as-traded closes, no cost-price fallback.
- lr003 fixed (test): the ETF volatility is the sample sd of exactly 60 log returns.
- lr014 fixed: the survivorship text says the bias does not cancel and favours trend.
- lr015 / lr017 fixed: every ETF's signal-day bar is required; cache dropped, one refetch, retry
  event before the fill day's open, error after; a gap month is never written (error pushed once).
- lr041 fixed: a complete final month counts (NYSE calendar).
- lr016 not done here: real, but the `lab-live-review-fixes` branch already fixes it (its lr021,
  `draft_note` dated by `et_session_date`), in a line this branch must not touch.
- lr040 deferred: the BIL-missing "held by rule" month still triggers the trading step's
  "targets missing" push and a nightly rebuild. It fails closed and the builder now reports the month
  itself (pushed once); a durable "held" record needs the shared trading step changed.

Every fix's test was proven by mutation (the source line reverted or mutated in place from a scratch
copy, the named test run and seen failing, the file restored): 14 mutations, 14 caught.

### Second-pass operator questions

1. The paper `sixty_forty` sleeve trades the risk-matched book (so paper d_t is the same quantity as
   the backtest primary). The alternative, a third arm or an unscaled paper control, was not built.
2. Guard B kept L9's exact bar (strictly above the 90th percentile), which needs a little more than
   beating 18 of 20. If "at least 18 of 20" was meant literally, it is a one-line change before merge.
3. The random rules' p uses trend's in-share over the whole read window (a property of the null, never
   traded). An expanding in-share up to each month is the alternative.

### Mac commands (read only, no freeze)

Coverage only (computes no return, writes nothing under `OUTPUT_DIR/lab_studies`):

    cd /Users/kevinlee/Stockpy-live && .venv/bin/python -m scripts.lab_backtest --study l4 --coverage-only --end 2026-11-30 --candidates-file ~/.stockpy_local/output/lab_studies/lab_candidates.txt --exclude-file ~/.stockpy_local/output/lab_studies/lab_exclusions.txt --bars-cache ~/.stockpy_local/lab_caches/l4_preview/from2005_bars_2026-11-30.pkl --etf-bars-cache ~/.stockpy_local/lab_caches/l4_preview/l4_etf_bars_2026-11-30.pkl

Do not run the read itself (without `--coverage-only`) before the scheduler freezes it: that is
reading the data. `--freeze` is for the scheduler only.

### Third pass: rebase onto the FMP bar store and the live-lab fixes (2026-12-02)

Rebased onto d33a4c13 (after #1599, the FMP bar store, and #1575, the live-lab review fixes).
L4 was written against the old dated-pickle bar caches, so the rebase changed how its ten ETFs load;
the method, the arms and every rule are unchanged.

- **A real crash fixed.** `lab_backtest --study l4` loaded the ETFs with `fetch or fmp_fetch_bars`.
  #1599 removed `fmp_fetch_bars`, so in production (no injected fetch) the first nightly L4 read would
  have raised `NameError`. Every existing test injected a fetch, so none saw it. The ETFs now load
  through `load_bars(fetch=None)`, i.e. the bar store, as their own job (`lab_backtest:l4_etf`,
  `--force` passed through), and a store refusal or failure exits like the stock bars do (nothing
  built, `EXIT_REFUSED` on a refused job). Two new tests drive the production path; both fail on the
  pre-fix line with that `NameError` (mutation proven) and pass now.
- **One snapshot, shared.** The scheduler passed L4 a dated pickle (`l4_etf_bars_<date>.pkl`) through
  `EXTRA_CACHES`. It now passes the store's per-family snapshot `l4_etf_bars_snapshot.pkl`
  (`SNAPSHOT_CACHES`, in L4's appended block), the file the sleeve builder's `l4` family reads, as
  `--bars-cache` already is for the stock bars.
- **Sleeve builder.** `load_family` keeps main's order: the finished-session refusal (lr030), then the
  store load inside main's fail-closed `except`. L4's ETF swap runs before the load, and
  `_l4_complete_bars` (never a degraded book) runs inside the same `try`, so a store failure on its
  retry also builds nothing. Its retry drops the snapshot with main's `_drop_cache` (dry-run aware)
  and re-reads the store with a job name and `--force`. Main's stale-last-bar hold (lr020) sees L4's
  empty stock universe, so it checks only held ETFs, which the completeness check already guarantees.
- **Tests.** Two builder tests pinned the dated file name; they now pin `bars_snapshot_name(...)`
  with every assertion kept (the shared cache, a complete pass leaving it, a late ETF dropping it).
  `tests/test_lab_scheduler.py`'s guard-log order is main's newer contract with L4 in its group list.
- **Docs.** `lab_README.md` kept both sides in commit order (L4's 2026-11-30 note after main's
  12-01/12-02 L10 notes, as #1575 did); `validation-and-signals.md` and `testing.md` keep main's new
  entries and L4's wording, with L4's sentence now naming the store snapshot.
