# Lab wave 1 cache pruning and L7 coverage-end protection: implementation plan

Follow-up to #1758 (br024), which pruned waves 2 and 3's dated caches and listed two gaps as
"Not covered" (`.claude/br32_lab_followups_walkthrough.md`).

## §0 Dependency check

- `execution/lab_files.py::prune_dated_caches` (br024) exists and does the deleting. No new logic
  for retention.
- `scripts/lab_guards.py::coverage_path(output_dir, name)` already names a coverage record's path.
- Pending-read status on the operator's Mac: **could not be checked** (the computer refused the
  attach, `at_capacity`). The design must be safe either way.

## Problem

1. Wave 1's `l2_facts`, `l3_facts`, `l8_facts`, `l8_mcaps` caches are never pruned
   (`Scheduler.prune_group_caches` skips every group without its own lottery). One file per night
   each.
2. `lab_sleeve_build.prune_l7_event_caches` protects only the current end. A held or cooling L7
   read needs `l7_events_<coverage end>.pkl`; after 7 days and 3 newer files the builder deletes it.
   The freeze then refetches from FMP and reads different rows from the ones its coverage froze.
3. The builder also prunes when the run has `--output-dir` and no `--cache-dir`, where the records
   under that output dir say nothing about the shared cache.

## Who reads a dated cache

| Reader | Which end |
|---|---|
| Scheduler coverage pass | current pinned end (wave 3: the refused pass's pinned end) |
| Scheduler `--freeze` | the coverage record's `end` |
| Scheduler L9 lottery-window call | bars snapshot only, no dated cache |
| Sleeve builder (all families) | current pinned end only |
| L15 | L13's cache, same end only |

So a group's needed files are: current end, its coverage record's `end`, its pending pinned end.
All three are already what `prune_group_caches` protects.

## Change

1. `execution/lab_files.py`: add `coverage_record_ends(record_path) -> list[str]`. No file: `[]`.
   A file with no readable ISO `end` (bad JSON, `null`, `{}`, `[]`, a non-date): raise. One rule for
   both callers.
2. `scripts/lab_scheduler.py::prune_group_caches`: drop the `carries_own_lottery` filter, so every
   group in `EXTRA_CACHES` / `MORE_CACHES` is covered with the same protection. Use the helper.
3. `scripts/lab_sleeve_build.py`:
   - `prune_l7_event_caches(cache_dir, current_end, *, protect=())`.
   - `SleeveBuilder.prune_caches: bool = True`; a `_prune_l7_caches(end)` method that reads L7's
     record first and deletes nothing (with a warning) when it can't.
   - `scheduler_stage` passes `sched.prune_caches`.
   - CLI `--run`: `prune_caches=args.output_dir is None or args.cache_dir is not None`, the
     scheduler CLI's rule.

No setting, no default change, no new dependency, no change to any read, target or result. The only
behaviour change is which cache files get deleted.

## Alternatives not taken

- Remove the builder's L7 pruning and leave it to the scheduler: `lab_sleeve_build --run` on its
  own would then prune nothing, and the change is bigger than the task.
- Keep every file a coverage record ever named in a separate list: records are write-once, so the
  record itself is that list.

## Tests (written first, watched failing)

- `tests/test_lab_scheduler.py`: wave 1 stale caches pruned by a whole pass; a held wave 1 read
  keeps its coverage-end cache and `--freeze` uses it; unreadable record deletes nothing of that
  group; `--output-dir` alone prunes nothing of wave 1. Update the two br024 tests that pinned
  "wave 1 stays".
- `tests/test_lab_sleeve_build_l7_l8.py`: builder keeps L7's coverage-end cache; deletes nothing
  with an unreadable record; `scheduler_stage` honours `prune_caches=False`; CLI `--run
  --output-dir` without `--cache-dir` prunes nothing.
- `tests/test_lab_scheduler.py` or `test_lab_*`: the helper's cases.

## Documentation updates

- `docs/RUNBOOK.md` §3.25 (pruning sentence).
- `docs/architecture/validation-and-signals.md`, `docs/architecture/testing.md`.
- `docs/known_issues/batch_review_32_fixes_2026_12.md` + `README.md` (br024 follow-up).
- `docs/experiments/lab_README.md`: a new dated note, **appended only**.
- Module docstrings in both scripts.

## Verification

Targeted `tests/test_lab_*.py`, then `make local-ci ARGS="--profile quick"`, then two independent
reviews (bugs; efficiency and bottlenecks) on the diff, fix findings, re-run.

## AGENT HANDOFF NOTES

- Never open anything under `OUTPUT_DIR/lab_studies`: coverage records and frozen reads hold blinded
  results. Tests build their own.
- `lab_files` is stdlib-only and must not import `scripts`.
