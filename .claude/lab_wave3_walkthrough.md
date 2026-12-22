# Lab wave 3 (L14 to L16): walkthrough

**No real bar, earnings row, dividend row, count or return has been read by this code.** All tests and timings use
synthetic data. Plan: `.claude/lab_wave3_implementation_plan.md`; law: the three study files.

## Phase A (modules and shared plumbing)
- `validation/lab_sector_reversal.py` (L14), `lab_earnings_cycle.py` (L15), `lab_dividend_month.py` (L16): schedules,
  books, coverage pass.
- `scripts/lab_guards.py`, `lab_scheduler.py`, `lab_backtest.py`: a third Holm family (m = 3), the shared 200-draw
  lottery, and the pre-freeze checks (`wave3_stop_problems`).

## Phase B (runners, loaders, scheduler, permanent STOP)
- `lab_backtest.py`: `run_l14` / `run_l15` / `run_l16` on two shared helpers, `_wave3_report` and `_wave3_read`.
  `report["stop"]` is in the coverage pass and the read. A triggered STOP returns before any book is simulated.
- `l14_schedules`, `l14_coverage` and `build_l14_books` take an optional `start` (default unchanged), so no L14 fill
  is before 2005-01-01.
- Loaders: `load_l13_events` gains `study=` and `peer_cache=` (L13's own call is unchanged) for L15;
  `load_l16_dividends` is one admitted job, 60 KB a call (an estimate). `docs/FMP_INTEGRATION.md` §31.
- Bars: from2004 for all three (L7's and L13's set). The windows can start on 2005-01-01 with no warm-up inside them, and
  the universe rule needs 60 earlier sessions.
- `wave3_input_problems`: a coverage pass on broken inputs is refused (exit 3) and retried, since a frozen STOP is
  permanent.
- `lab_guards.coverage_stop` and `Scheduler.stopped`: the read never runs; one log line, one push, p = 1 with m = 3;
  the family-final line names the group. `--freeze` by hand is refused too.
- Tests: `tests/test_lab_wave3_runners.py`; `test_lab_wave3_plumbing.py` and `test_lab_scheduler.py` updated.

## Phase C (freeze integrity, 2026-12-21, after two reviews)
- `wave3_input_problems`: sanity floors on usable input by member-month (`WAVE3_INPUT_FLOORS`: 60 / 50 / 25%), at the
  coverage pass and before the read's books. Refused, never a STOP.
- `lab_guards.coverage_stop`: a STOP with short rebalances is not final until `--release-short`.
- `wave3_frozen_coverage` / `wave3_pin_problems`: a read needs a readable, not-stopped coverage with its window start and
  data end; L15's own cache keeps every row it resolved (L13's is unchanged).
- Scheduler: `.coverage_pending_<study>` pins the end while a fetch is missing (not for a complete but unusable download,
  whose cache would be reused for good) and pushes once per reason set; `--release-failed`; `.freeze_refused_<study>`
  stops a repeated refusal of waves 2 and 3, `--release-refused`.
- `load_l16_dividends` and L15's use of `load_l13_events` save what they fetched when an exception escapes the loop.
- `load_ticker_sectors`: a blank cell is no label (today's file: same map).
- Declined: an in-process memo of the lottery books, and a run time limit. No pruning of dated caches: the scheduler has
  no precedent, and pinning ends the pile-up.
- Tests: `tests/test_lab_wave3_freeze_integrity.py`.

## Cost (synthetic, 1,064 universe members, 2004 to 2026, 4-core container, other jobs partly running beside it)
Read without the gate: 347 s (L14), 367 s (L15), 357 s (L16), peak about 1.1 GB; the 200 lottery books dominate.
Universe build about 25 s, coverage 1 to 8 s. The gate, the bar load and the downloads are not in these figures. Each read
runs once, so the first pass that reaches all three takes about 20 minutes more plus those; later passes add nothing.

## Open
- The `/dividends` byte estimate needs the first real run's measured mean.
- L15's window rests on FMP's report history, L16's on FMP's dividend history: both unmeasured here.
