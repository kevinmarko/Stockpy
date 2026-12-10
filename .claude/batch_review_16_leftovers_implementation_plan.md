# Batch review 16 leftovers: implementation plan (2026-12-10)

Batch review 16 (`docs/known_issues/batch_review_16_fixes_2026_12.md`) left three minor findings open,
parked "until the file is next touched or batch review 17". Eleven reviews later they were still open.

1. **br020** (`pilots/lab_scoreboard.py::_lab_reads`): read the eligibility record for every lab group,
   not only `start_rule` groups. Record read dates win ("set from the actual start"); a group decided
   not to paper trade shows no paper read; an undecided group or an unreadable eligibility file keeps
   the registered dates. Test fails on main first.
2. **br022** (`validation/lab_etf_trend.py::random_rule_schedules`): compute each traded day's
   inverse-volatility slots once, outside the per-rule loop. Same seeds and draw order, so the output
   must be bit-identical; a test pins it to the old formula on three panels.
3. **br003** (`pipeline/production_steps.py` advisory second pass): measure, don't change. The cycle
   profile gives the whole advisory step's time; close the finding with the numbers.
4. **br019 remainder** (coverage-only L4 loading the stock universe): moot once L4 froze (checked on
   the Mac, read-only); record that.

Docs: the review 16 rows, opening paragraph and footer (`raised=22 fixed=15 open=0`), the
`docs/known_issues/README.md` row. No settings, no defaults changed, no paper behavior change
(br020 is a read-only display, br022 is bit-identical). Gate: targeted tests plus
`make local-ci ARGS="--profile quick"` (runtime tier: `pilots/`, `validation/`).
