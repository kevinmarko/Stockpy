# Lab live review fixes: implementation plan (2026-11-30)

Scope: the review findings on the live paper-lab code (lr018-lr045) and the operator's L3 read-date
decision. Paper lab only: no real money, no Robinhood, no `.env`, no settings default changed.
Merge after the 2026-12-01 scheduler pass. Frozen reads are never re-run or rewritten.

## Steps

1. **Verify each finding against `origin/main`** (none refuted; lr035-lr037 are test gaps).
2. **L3 read dates** (operator): `execution/lab_registry.py` L3 -> fidelity 2027-04-01, edge
   2028-01-03 (from its first fill 2027-01-04); paper start stays 2026-12-01. Consumers checked:
   `pilots/experiments.py` (ETA only), tests; `lab_eligibility` does not read them; no
   `pilots/lab_scoreboard.py` on main; no L3 row in the webapp mock.
3. **lr018** `scripts/lab_sleeve_build.py::write_marks` + new
   `PaperAccountStore.corporate_action_effects_after`: a sleeve with a corporate-action effect
   whose ex-date is after the pinned session gets no mark; unreadable = no marks.
4. **lr019** `l1_vix_hold_reason` + `lab_books.spy_below_year_ago` (pure extraction): hold the
   managed target without a same-day VIX print only when the crash filter can bind.
5. **lr020** `stale_last_bars` + `STALE_LAST_BAR_MAX_FRAC = 0.02` in `load_family`; drop the bars
   cache on a hold so the retry refetches.
6. **lr030** rehearsal cache dir, refuse the scheduler's, refuse unfinished sessions;
   `load_bars` never writes/serves a cache short of its end.
7. **lr031 / lr021** scheduler freeze line in `freeze_read` (identical hunks to held #1567);
   ET-dated draft note.
8. **lr033** `freeze` via `lab_files.write_once`; **lr034** ET date in `lab_status`.
9. **lr038** boundary tests (+1e-12 guard on the relative leg, a real defect found by them).
10. **lr043** status redaction; **lr039 / lr044 / lr045** dated notes; `worst_month` in summaries.
11. **Tests** for every fix, each shown to fail on the old code (mutation or file revert).

## Documentation

- `docs/experiments/lab_README.md`: two dated notes (L3 amendment; mechanics items 1-11).
- `docs/experiments/l3_quality.md`: dated amendment. `docs/experiments/l1_momentum.md`: dated note
  (same-day VIX; worst month not computed in the frozen read).
- `docs/known_issues/lab_live_review_fixes_2026_11.md` + README row.
- `docs/architecture/execution.md`, `validation-and-signals.md`, `testing.md`.
- No CLAUDE.md change (no rule or command changed).

## Gates

Targeted lab tests and every test importing a changed module, then
`.venv/bin/python scripts/local_ci.py --profile quick`.
