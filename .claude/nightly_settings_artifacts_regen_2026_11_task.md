# Nightly settings-artifact regeneration (2026-11-25): task tracker

- [x] `scripts/regenerate_settings_artifacts.py` (worktree, pre-check, path invariant, self-check, unforced push + one retry)
- [x] Wire into `scripts/nightly_local_ci.sh` (own status file, never changes the exit code, off switch)
- [x] Gate `TestCommittedArtifactIsFresh` on `STOCKPY_CHECK_GENERATED_ARTIFACTS=1` (both files)
- [x] Tests: real-git suite (13) + wrapper step tests (4 new); mutation check
- [x] Fix found by the real run: CLI import path (sys.path shim + subprocess test)
- [x] Fix found by the real run: byte diff would commit every night (freshness tests decide)
- [x] Docs: RUNBOOK §5.1b, README, testing index, skill (both trees), known-issues write-up + index
- [ ] Targeted tests + quick local-ci on the final head
