# Batch review 11: study read fixes (walkthrough)

Branch `batch-review-11-study-read-fixes`, based on b6e92452 (the head of the unmerged S6 PR 2,
kevinmarko/Stockpy#1548). Four verified findings from a batch code review. Neither S4 nor S6 is active,
so no study data is read or changed.

## 1. The hard-stop cohort is cut at the hard stop (S4, and S6)

**Problem.** `_build_deferral_report` took `entries[:planned]` at read time. Collection stopped only
once the read froze, never at `hard_stop_weeks`. An entry made after the hard stop joined the cohort
while the read was pending. As a post entry, or with a B opened after the mark session, it returned
`marks_pending`, and each new extended entry pushed the freeze back again. The reviewer's repro
(45 resolved entries, then a post entry on 2027-09-07, after the 2027-09-06 stop) gave
`cohort_entries=46` with `marks_pending`, so the read never froze.

**Registration.** The S4 D2 PR 2 note says: at "the hard stop (then the cohort is every entry resolved
by then; those still pending are dropped and counted)".

**Fix.**
- `execution/rule_studies.py::hard_stop_date` / `hard_stop_instant` give one hard-stop instant: 00:00 ET
  on `start_date + ceil(7 x hard_stop_weeks)` days. That is the first ET day on which the read's own
  `weeks_elapsed >= hard_stop_weeks` turns the read point on. A test pins that the two agree.
- `_build_deferral_report` (S4): at the hard stop, the cohort is the first 80 entries whose A
  `source_entry_ts` is at or before that instant.
  - "Resolved by then" means resolved by that instant. A cohort entry whose deferral was still
    pending then is dropped as `pending_at_hard_stop` and counted. That covers a `resolved_at` after
    the instant, an unreadable `resolved_at` (fail closed), and a status that is still pending.
  - The planned read point (the first 80 all resolved) still applies when all 80 were made and
    resolved by the hard stop.
  - Disclosed in the report: `hard_stop_at`, `post_stop_entries_excluded`, `resolved_after_hard_stop`
    and a note. The CLI prints them on a "Hard stop at ..." line.
  - The coverage line counts the cohort against live decisions up to the day before the hard-stop
    date.
- `_build_sizing_report` (S6). The registration wording differs ("UNDERPOWERED: the hard stop came
  short of n or of 25 divergent pairs"). It is a count taken at the hard stop, so the same cut
  applies: post-stop entries never complete a cohort the hard stop left short, and are never waited
  on. A cohort of 100 reached before the stop is unchanged.
- Collection (`execution/rule_shadow.py`) stops opening new S4 and S6 legs from the hard-stop instant
  (`summary["hard_stopped"]` / `info["hard_stopped"] = "hard_stop_reached"`). It is checked after the
  pause check.
  - Open legs still exit, and a pending S4 B still resolves (kept for audit; the read drops it as
    above).
  - This is clean because the B resolution already runs before the pause and stop checks.

**Tests.**
- `tests/test_rule_study_read_s4.py`: the repro, extra post-stop entries change nothing, a pre-stop
  entry whose B resolved after the stop, an unreadable resolution time, 80 resolved before the stop
  is still the planned read, nothing is cut before the stop, and the instant equals the read's hard
  stop.
- `tests/test_rule_study_read_s6.py`: post-stop entries never complete a short cohort; a post-stop
  100th entry never holds the freeze.
- `tests/test_rule_shadow_s4_deferral.py`: no new A legs after the stop while B still resolves;
  `hard_stop_date` matches `weeks_elapsed`.
- `tests/test_rule_shadow_s6_sizing.py`: no new S6 legs after the stop.
- Run against the old read code (with only the read and CLI files swapped back), the 7 new read tests
  plus the updated status-name test fail.

## 2. `b_multiple_unavailable` instead of `b_missed_session`

**Problem.** A priced BUY cycle whose live multiple was unreadable left nothing on the row, so the pair
resolved as `b_missed_session`.

**Fix.** This follows the unpriced-quote pattern.
- New nullable column `rule_shadow_deferrals.b_multiple_unavailable_cycles`. The store's
  `_migrate_added_columns` now migrates the deferrals table too, and `read_deferrals` selects only the
  columns an un-migrated table has, as the legs read already does.
- New `bump_deferral_multiple_unavailable`, and new status `b_multiple_unavailable`. Unpriced cycles
  still take precedence.
- The read lists the status in `DEFERRAL_DROPPED_STATUSES`. The pair is still dropped and counted, so
  the verdict effect is unchanged.

**Tests** (`tests/test_rule_shadow_s4_deferral.py`):
- the new status resolves;
- a multiple that becomes readable again in the same session still opens B;
- unpriced cycles win;
- an un-migrated table reads and then migrates.

## 3. S6 pauses while `PAPER_PIPELINE_FLAT_PROBE_SIZING` is on

**Problem.** With the key on by hand, every entry logs `sizing_source="flat_probe"`, so S6 skipped
each one as `sizing_source_unavailable` while still showing active.

**Fix.** `_sizing_pause_reason` returns `PAUSE_FLAT_PROBE_SIZING_ON = "flat_probe_sizing_on"` after the
existing checks, and only on `is True`.
- The card (`pilots/rule_studies.py`) and the queue (`pilots/experiments.py`) show
  `rs.pause_reason(study)` as is.
- The webapp shows the raw string: S6 renders through `GenericStudyCard`, as "Paused
  (flat_probe_sizing_on)". It has no code-to-label map, so nothing crashes.
- `rule_study_promotion` calls `pause_reason` only for entry studies, so an S6 ADOPT, which writes
  the key after the read is frozen, is unaffected.

**Test:** `tests/test_rule_shadow_s6_sizing.py::test_flat_probe_sizing_on_by_hand_pauses_s6_instead_of_skipping_silently`.

## 4. One shared read-only `EntryDecisionStore` per cycle

`_LazyEntryDecisionStore` wraps the injected store, or opens one read-only store on first use.
`run_rule_shadow` builds one per cycle and passes it to both the S4 and S6 openers.

**Test:** `test_one_decision_store_is_opened_per_cycle_for_s4_and_s6`. It fails when the old
per-study behaviour is patched back in.

## S2 / S3 conformance (no code changed: both are active)

- **S2.** Code: `execution/rule_study_read.py::build_report`, `entries = entry_table(legs, study)` and
  `cohort = entries[: study.planned_entries]`. Registration: `docs/experiments/s2_atr_stop.md:120-122`,
  "If that comes first, read what exists".
  - The code reads what exists at read time, not at the hard stop. A read that pends past the stop
    (agreement or inference unavailable) takes post-stop entries into a cohort that was short of 100.
  - That can turn UNDERPOWERED into a measured verdict, and it departs from the strict reading.
  - It cannot deadlock: an exit study never pends on stored-close marks, because open legs are marked
    at `last_price`.
- **S3.** Code: `execution/rule_study_read.py::_build_entry_core`, `days = _parse_observed(...)` and
  `read_days = days[:planned] if ... else days`. Registration: `docs/experiments/s3_entry_rules.md:184`
  ("at the hard stop with fewer, all of them") and `:356-358`.
  - At the hard stop with fewer than 60 observed sessions, the code uses every observed session before
    the read day, including ones after the stop if the read pends.
  - This is the same gap as S2, but it is moot in practice: 60 sessions come about 12 weeks after the
    re-base, well before the 26-week stop.

## Verification

- `env OMP_NUM_THREADS=1 .venv/bin/python -m pytest tests/test_rule_study_read*.py tests/test_rule_shadow*.py
  tests/test_rule_studies.py tests/test_rule_study_queue.py tests/test_rule_study_promotion.py -q -n 2`:
  878 passed.
- Other test files that touch the changed modules (report CLI, pilots cards and experiments, sleeves,
  promotion e2e, isolation, flat probe, process caches): 531 passed. A wider sweep earlier in the session
  over every test importing these modules: 1525 passed.
- `ruff check --select=F821,F822,F823,E9` on the changed files: clean. Running all `F` rules finds only
  two issues, both already present: a duplicate `StoredCloses` re-export and an unused `timezone`
  import in a test.

## Defaults changed

None. The new pause and the hard-stop stop only change behaviour that was already broken. Both studies
are queued, not active.
