# br024 / br029 follow-ups: walkthrough

## br024: wave 2's dated caches were never pruned
- `execution/lab_files.py::prune_dated_caches` now holds L7's retention (newest 3 dated files, anything within
  7 days, the current end). `scripts/lab_sleeve_build.py::prune_l7_event_caches` calls it, unchanged in behaviour.
- `Scheduler.prune_wave2_caches` runs after each pass for `l11_facts` and `l13_events`. The file named by the
  group's coverage `end` (the one `--freeze` reads) is always kept. A coverage record with no readable `end`, an
  unknown pinned end, a dry run, or `--output-dir` without `--cache-dir` deletes nothing.
- A correction to the finding: a pending read reuses the coverage `end`, so it does not add a file per night.
  New dated files come only from coverage runs.

## br029: L11's window flag read False on every real run
`window_matches_registered` became `window_matches_coverage_pass`: the read's first usable year against the 2012
the coverage pass found. The L11 note calls only the 2010 floor "registered", and the primary window is a rule.
Item 3 of the books' choices note had defined the flag as "still says 2012". A label only; nothing acts on it.

## Reviews (two independent Sonnet reviewers, two Sonnet fixers)
| Finding | Outcome |
|---|---|
| `--output-dir` without `--cache-dir` could delete a pending read's cache in the shared folder | Fixed, tests through `main()` |
| A coverage record holding `null` pruned instead of deleting nothing | Fixed |
| No wave-2 test pinned "keep the newest 3"; a wave-1 assertion was vacuous | Fixed, checked by mutation |
| Imprecise wording in the L11 note, br024 row, "Behaviour changed" list; a stale `study_start` comment | Fixed |
| `pinned_end` computed per group; a test watched the wrong logger | Fixed |
| Cache-name list repeats `argv()`; `L7_EVENT_CACHE_*` aliases; `MORE_CACHES` handling | No action: a few lines each, used by tests |

## Not covered
- The sleeve stage's L7 pruning (older code) protects no coverage `end` and ignores `--output-dir`.
- Wave 1's `l2_facts`, `l3_facts`, `l8_facts`, `l8_mcaps` dated caches are still unpruned.
- Nothing was run against real lab data; no lab result was read or printed.
- The L11 read is write-once: it carries the new flag only if the Mac's live checkout has this change before the
  pass that freezes it.

## Verification
On `fcda1a9`: all `tests/test_lab_*.py` plus the review-32, agent-docs, artifact-naming and settings tests, 1273 passed, 3
skipped; `ruff --select=F821,F822,F823,E9` clean. The quick local gate table is in the PR.
