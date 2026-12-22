# Batch review 32 follow-ups: br024 and br029 (lab)

## 0. Dependency check
`main` at aaec131. No new dependency, setting or environment variable. No lab result is run, read or printed.

## br024: wave 2's dated caches are never pruned
- One pruner, `execution/lab_files.py::prune_dated_caches`, holds L7's retention (newest 3, 7 days).
  `prune_l7_event_caches` keeps its name and calls it.
- `Scheduler.prune_wave2_caches` runs after each pass, over the scheduler's own `EXTRA_CACHES` / `MORE_CACHES`
  tables for the wave-2 groups (today `l11_facts`, `l13_events`; L12 has none).
- `--freeze` gets its cache from the coverage record's `end`, so that date is protected. An unreadable record,
  or no calendar, deletes nothing. A dry run deletes nothing.
- (From review) With `--output-dir` and no `--cache-dir` the wave-2 pruning is off: the dates to keep would
  come from one output dir while the files deleted sit in the shared cache.

## br029: L11's window flag
The L11 note calls only the 2010 floor "registered"; the primary window is a rule (first usable year). So
`window_matches_registered` becomes `window_matches_coverage_pass` (against the coverage pass's 2012). Nothing
acts on it, so this changes no study method.

## Documentation
Dated notes in `l11_net_issuance.md` and `lab_README.md`; batch review 32 rows and counts; the known-issues
index; `validation-and-signals.md`, `testing.md`, `RUNBOOK.md`.

## Out of scope
Wave 1's `l2_facts`, `l3_facts`, `l8_facts` and `l8_mcaps` dated caches are also unpruned. The sleeve
stage's older L7 pruning protects no coverage `end` and still runs under `--output-dir`.

## AGENT HANDOFF NOTES
The L11 read is write-once: it carries the new flag only if this is on the Mac's live checkout before the
nightly pass that freezes it.
