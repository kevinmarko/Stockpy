# Paper lab wave 3 (L14, L15, L16): implementation plan

Operator decision, 2026-12-21: "All three, corrected". Backtest only; no sleeve, no default changes, no trading path.
The rules are in `docs/experiments/l14_residual_reversal.md`, `l15_earnings_cycle.md` and `l16_dividend_month.md`.
They are fixed: code follows them, and a gap is a dated note there, committed before any real data is read.

## PR 1: registration (docs, registry entries, index, shortlist correction)
Merge before the 02:30 ET pass of 2026-12-22. It changes nothing the pass reads.

## PR 2: the build. Do not merge before that pass has finished.

**Phase A, four parallel pieces with separate files.** No piece computes d_t on real data; tests use synthetic panels.

1. *Shared plumbing* (Opus): `scripts/lab_guards.py`, `scripts/lab_scheduler.py`, and the freeze parts of
   `scripts/lab_backtest.py`.
   - `WAVE3_GROUP_FILES`, `FAMILIES["wave3"]`, and one tuple of the families that carry their own lottery and
     pre-freeze check, replacing each `== "wave2"` test.
   - The guards-log key becomes `<family>_guards`, the family-final line runs per family, and `BOUNDS_LINE` covers
     three families (at most 15%).
   - Wave 3 reads carry `guard_inputs.wave2_lottery` (the same registered table, the same key).
   - Wave 1 and wave 2 output stays identical except the bounds line. Frozen reads are never rewritten.
2. *L14* (Sonnet): `validation/lab_sector_reversal.py`, `tests/test_lab_l14_sector_reversal.py`. Reuses
   `short_term_return`, `losers_count`, `week_end_signal_days`, `universe_asof`, `rank_members`, `sector_peer_groups`.
3. *L15* (Sonnet): `validation/lab_earnings_cycle.py`, `tests/test_lab_l15_earnings_cycle.py`. Uses L13's row filter
   without the split cutoff.
4. *L16* (Sonnet): `validation/lab_dividend_month.py`, `tests/test_lab_l16_dividend_month.py`, and a `job=` parameter
   on `data/fmp_client.py::dividends`, as `earnings` has.

Every module exposes a frozen params dataclass, `<x>_schedules(...)` (arms plus a per-signal log), `build_<x>_books(...)`
and, for L15 and L16, `<x>_coverage(...)` with the registered window and STOP rule and no return in it.

**Phase B, wiring** (Opus): `run_l14`, `run_l15`, `run_l16` in `scripts/lab_backtest.py` as delimited blocks, `--coverage-only`
for each, L16's admitted dividend loader with its own dated cache, L15's events through `load_l13_events`' path with its own
cache, scheduler entries, and the runner tests.

**Tests every group needs:** a lookahead perturbation (mutate everything after the signal; the target is bit-identical) with a
leaky variant that must fail it; known answers on small panels; holiday weeks; empty and thin books; both arms on one
pool; freeze refused on a bad read; registered table hash; coverage output holding no return.

**Phase C:** two independent reviews, every finding fixed by two fixer agents, targeted lab tests, then
`scripts/local_ci.py --profile quick`.

## Documentation step
Study files (dated build note, status), `lab_README.md` (index, dated note), `docs/architecture/validation-and-signals.md`,
`docs/architecture/testing.md`, `docs/FMP_INTEGRATION.md` (the `/dividends` job). `CLAUDE.md` needs no change.

## Risks
- FMP budget: L16 is about one small call per universe member, once. A refusal exits 75 and retries the next night.
- Runtime: each group also builds the 200 lottery books. The scheduler already does this for L11 to L13.
