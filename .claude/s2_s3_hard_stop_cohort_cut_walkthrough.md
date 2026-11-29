# S2/S3 hard-stop cohort cut — walkthrough

Branch `s2-s3-hard-stop-cohort-cut`, off `origin/main` 7a02915d (kevinmarko/Stockpy#1552, which cut
S4/S6 at the hard stop and left S2/S3 for the operator).

**Operator decision, 2026-11-29:** cut S2's and S3's cohorts at the hard-stop instant too. Read the
registration wording ("If that comes first, read what exists"; "at the hard stop with fewer, all of
them") as what exists / all of them *at the hard stop*.

## The gap

`rule_studies.hard_stop_instant(study)` is 00:00 ET on `start_date + ceil(7 x hard_stop_weeks)` days,
the first day the read's `weeks_elapsed >= hard_stop_weeks`. S4/S6 already cut there. S2 still read
`entries[:planned]` and S3 `days[:planned]` with no date cut, so a read still pending past the hard
stop (agreement or a verdict unavailable) could fill a cohort the stop left short with later entries
or sessions and turn UNDERPOWERED (S2) / NOT_MEASURED (S3) into a measured verdict.

## What changed

`execution/rule_study_read.py`

- **S2 (`build_report`, the exit-kind path).** At the hard stop, `stop_at = hard_stop_instant`,
  `eligible, post_stop = _cut_at_hard_stop(entries, stop_at)`, `cohort = eligible[:planned]`, and
  `n_reached` counts `eligible`. Past the hard stop the report adds `cohort_entries` and
  `_hard_stop_disclosure` (`hard_stop_at`, `post_stop_entries_excluded`, `post_stop_note`).
  `entries` stays every entry with legs; `guard_blocked_per_arm.legs` stays all entries (its
  `cohort` counts follow the cut cohort). The **shadow agreement stays over every entry**, as in the
  S4/S6 reads: it checks the A-shadow mechanism against live, it is not the cohort, and cutting it
  could leave S2 pending with too few comparable closes.
- **S3 (`_build_entry_core`).** New `_cut_sessions_at_hard_stop(days, study, hard_stop)`: at the hard
  stop only the observed sessions dated **before the hard-stop date**. S3 dates sessions by ET date
  and enters legs from 04:00 ET, so "dated before the hard-stop date" is exactly "at or before the
  00:00 ET instant". `read_days = _fixed_read_days(study, eligible_days)` (the same expression as
  before) and `days_reached` counts `eligible_days`. New `_entry_hard_stop_disclosure`: the same keys,
  with `post_stop_entries_excluded` counting observed **sessions** and `post_stop_note` saying so.
  - `entries`, `divergent_days/weeks_per_arm`, the agreement (`entry_agreement(..., read_days)`) and
    the book already run over `read_days`, so they follow the cut with no change.
  - `sessions`, `unobserved_sessions` and `legs_outside_observed_sessions` stay collection counts over
    `[start, today)`: collection continues until the read freezes, these never enter D or a verdict,
    and `sessions = read_sessions + post_stop` when the planned n was not reached, so the CLI's "the
    read uses the first N of them" stays true.
- **S3 paper-sleeve read (`build_sleeve_read`).** The same cut, judged on the pinned book day
  (`weeks_elapsed(study, book_today)`, i.e. the frozen shadow's `today_et`), with the same disclosure.
  Without it the sleeve window would differ from the cut frozen shadow's and pend forever ("read
  window ... differs"). `_capacity_by_arm` runs over the same `read_days`. `freeze_or_load_sleeve_read`
  recounts nothing.
- Comments: the S3 "Entry studies" block.

`scripts/rule_study_report.py`: the module docstring; `_hard_stop_lines(rep, sessions=...)` now also
prints for S2 (after its READ POINT line, which adds "Cohort N entries." past the stop), S3 ("N observed
sessions after it excluded") and the sleeve block; re-exports the two new helpers.

`tests/test_rule_study_read_module.py`: the two new names in `RULE_STUDY_MOVED`.

## Invariant: before the hard stop nothing changes

Both studies are collecting live. Before the hard stop `stop_at` is None: no cut, no new key.

- The tests compare each pre-stop report with the same report while `hard_stop_instant` is patched to
  unknown (the cut disabled: the old code path), for S2 progress and read point (10 and 30 entries, on
  TODAY and on the day before the stop), the S3 shadow (read point and progress) and the S3 sleeve read.
  They also pin the exact pre-change key sets (`S2_KEYS`, `S3_KEYS`), and those tests pass on 7a02915d
  too.
- A scratch check loaded 7a02915d's `rule_study_read.py` beside the new one: 62 pre-stop reports
  (S2 over 4 cohorts x 3 days x real closes readable/unreadable x compute_results; S3 over 3 planned
  sizes x decisions readable/unreadable x compute_results; the sleeve read frozen/unfrozen) were
  byte-identical as JSON.

## Collection is unchanged

The shadow (S2 and S3) and the S3 rule-arm sleeves keep collecting after the hard stop until the shadow
read freezes (`rule_shadow._settling`; the sleeves stop new entries after the freeze, as decided
earlier). **Post-stop legs are still collected but never read.** The S4/S6 `hard_stopped` collection
stop was not extended to S2/S3: the read cut is enough.

## Webapp

No change. The Pilots rule-study card (`pilots/rule_studies.py::_progress`) copies a fixed key list
per kind (`_ENTRY_PROGRESS_KEYS`, `_DEFERRAL_PROGRESS_KEYS`, `_SIZING_PROGRESS_KEYS` and the S2
fields), and none of them is a disclosure key. A frozen read is passed through whole
(`card["frozen_read"]`), but the shared `RuleStudiesPanel.tsx::FrozenResults` renders only its
`results` (verdict and reason per arm) and `recommended_arm`, so the new keys are ignored there for
S2/S3 as for S4/S6; `webapp/src` references `hard_stop_at` / `post_stop_entries_excluded` nowhere. The
disclosure is in the CLI and the frozen read JSON. `sample_eta` keeps projecting from the uncut counts (a progress projection that already
flags dates after the hard stop).

## Docs

Dated 2026-11-29 notes (no registration text edited): `docs/experiments/s2_atr_stop.md` (Amendments)
and `docs/experiments/s3_entry_rules.md` (Amendments). `docs/architecture/testing.md` indexes the new
test file.

## Tests

`tests/test_rule_study_read_s2_s3_hard_stop.py` (16 tests). On 7a02915d, 8 fail (every past-the-stop
case) and 8 pass (the instant checks and the pre-stop invariance, as they should).

- S2: instant = the read's hard stop; pre-stop unchanged (4 parametrized); 12 pre-stop + 14 post-stop
  entries: uncut ADOPT, cut UNDERPOWERED on 12, disclosed, CLI line; a read pending at the stop
  (closes unreadable) freezes UNDERPOWERED once readable despite post-stop entries; the planned read
  point (24 before the stop) still wins with the pre-stop results; an entry at the instant is in, one
  second later out.
- S3: instant = the read's hard stop; pre-stop unchanged (shadow, progress); a 2-week hard stop:
  uncut ADOPT for B on 43 sessions, cut NOT_MEASURED on the sessions before 2026-12-09 (3 ISO weeks),
  disclosed, CLI line; a pending read (decisions unreadable) freezes NOT_MEASURED; the planned read
  point (10 sessions) still wins with the pre-stop results; the sleeve read takes the same cut window
  as the frozen shadow (no "differs" pend), and is unchanged before the stop.
