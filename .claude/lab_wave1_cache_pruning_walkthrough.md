# Lab wave 1 cache pruning and keep markers: walkthrough

Follow-up to #1758 (br024). Plan: `.claude/lab_wave1_cache_pruning_implementation_plan.md`.

## What a dated cache is, and why deleting one matters

The paper lab saves what a vendor returned into `<stem>_<end>.pkl` under
`LOCAL_DATA_ROOT/lab_caches/scheduler/`. A group's one-time read (`--freeze`) opens the file named by
the `end` in that group's write-once coverage record. If the file is gone, `--freeze` fetches again,
and the vendor may return different rows from the ones the coverage was frozen on. A wrong delete
cannot be undone.

## What changed

1. **Wave 1 is pruned.** `Scheduler.prune_group_caches` now covers every group with a dated cache
   (before, only waves 2 and 3).
2. **The sleeve builder keeps L7's coverage-end file**, and follows the same "may I prune?" rule as
   the scheduler (`lab_scheduler.may_prune_caches`).
3. **Keep markers.** `<stem>_<end>.pkl.keep` is written beside each cache a coverage record names,
   and no pruner that has this code deletes a marked date. They are written at three points: by the
   coverage pass before it writes the record (no marker, no frozen coverage: an error event, retried
   next pass), at the start of every scheduler pass but a dry run, and before anything is pruned.
   The sleeve builder on its own marks L7 only, when it reaches L7's rows.
4. **One definition each** for the record's end (`lab_files.coverage_record_ends`), the record's path
   (`lab_guards.coverage_path`) and the CLI pruning rule.

## Why markers were needed (found in review)

The first version protected files by reading coverage records under `OUTPUT_DIR`, and switched
pruning off for `--output-dir` without `--cache-dir`. But `OUTPUT_DIR` can also come from the
environment or `.env` (`.env.example` ships a relative `./output`), while the cache folder is
machine-wide. A lab command run from another checkout saw no records and deleted files the live lab
still needed. The reviewer reproduced this on both CLIs.

Comparing resolved paths instead was rejected: it would turn nightly pruning off on any machine whose
`.env` sets its own `OUTPUT_DIR`. A marker travels with the cache, so it needs no configuration.

## Reviews and outcomes

Two rounds of two independent reviews. First round, given the diff (Opus: bugs; Sonnet: efficiency
and design):

| Finding | Outcome |
|---|---|
| `OUTPUT_DIR` override deletes needed caches (high) | Fixed: keep markers |
| Builder's dry-run guard untested | Fixed: test added, mutation-checked |
| Explicit shared `--cache-dir` with another output dir | Covered by markers |
| Dangling symlink or missing `lab_studies` reads as "no record" | Covered by markers once written |
| Pruning rule written twice; record path defined twice | Fixed |
| Stale sentences; repeated and slow tests | Fixed |
| `--output-dir` alone wrote no marker (raised by a fixer) | Fixed: markers are written even when pruning is off |
| L7 is pruned by both the scheduler and the builder | **Kept.** Without the builder's, a hand-run `lab_sleeve_build --run` would never prune |
| A read frozen by hand has no coverage record | **Not changed.** A frozen read is never re-run; scheduler reads always have a record |

Second round:

| Finding | Outcome |
|---|---|
| A crash between the freeze and the pruning leaves a cache unmarked | Fixed: the three marking points |
| Two behaviours tested only by calling the helper | Fixed: whole-path tests |
| Rollout order not stated | Documented (RUNBOOK §3.25, `lab_README.md` note) |
| The end a refused coverage pass pinned is not marked | **Not changed** |
| Stale comments, docs and duplicate tests | Fixed |
| L15's pending read could lose L13's cache file (raised by a fixer) | **Not a gap.** `load_l13_events` saves every resolved row into L15's own cache, whatever its source, and that cache is marked at L15's freeze |

The second round's fixes were checked by tests and by the lead session. No further independent
review was run on them.

## Rollout order

The first lab run after deploying this should be a real (not dry) scheduler pass from the live
checkout; the nightly timer's pass is one. `lab_sleeve_build --run` is not enough: it marks L7 only.
Wave 1's caches were never pruned before and have no markers yet. A checkout on older code ignores
markers and should be updated, or not used for lab runs.

## Not covered

- **Pending reads were not checked.** The operator's computer could not be reached, so it is unknown
  whether any wave 1 read is still waiting.
- Caches frozen before this change have no marker until the first real scheduler pass (see "Rollout
  order"). Until then a run on another `OUTPUT_DIR` can still delete a pending read's cache.
- A checkout on older code ignores markers.
- The end a refused wave 3 coverage pass pinned is not marked. Losing that file costs a refetch of a
  coverage that was never frozen.
- Two runs on different output dirs share no lock: one pruning while another is still in its
  coverage pass can delete a cache before it is marked.
- Markers are permanent, including ones from scratch `--output-dir` runs, so disk use grows slowly.
- A cache deleted before this change stays deleted.

## To see which reads are waiting (names only, opens nothing)

A group is waiting if it has `<name>_coverage.json` and no `<name>_backtest.json`:

```bash
ls <OUTPUT_DIR>/lab_studies/
```

## Verification

Run on commit `75c79d7` (clean worktree, rebased on `origin/main`):

- `tests/test_lab_*.py` plus the agent-docs, artifact-naming, settings-census and no-iterrows guards:
  1678 passed, 3 skipped.
- `make local-ci ARGS="--profile quick"`: lint, webapp typecheck, webapp tests, webapp build and
  bandit PASS; `ml-audit` and `ml-lookahead` skipped (no watched path changed).
- Mutation checks: removing the freeze-time marker fails 3 tests; removing the pass-start marker
  fails 4; ignoring markers in the pruner fails 5.

The only commit after `75c79d7` is this section.
