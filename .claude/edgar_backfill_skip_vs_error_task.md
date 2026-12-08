# EDGAR backfill skip-vs-error (task)

- [x] Split no_cik/no_facts out of the "errored" count, name both groups
- [x] Tests: mixed run (no CIK, no facts, real exception) and clean run
- [x] Fail-before on origin/main (2 failures)
- [x] Targeted tests (66 passed) + quick tier gate
- [ ] Merge, deploy with #1680-#1683
