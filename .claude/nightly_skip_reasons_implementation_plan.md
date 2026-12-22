# Nightly skip reasons: plan
Add `-rfEs` to the `nightly` step's pytest call in `scripts/local_ci.py`, pin it in
`tests/test_local_ci.py`, and note it in `docs/RUNBOOK.md` §5.1b and the SQLite-leak known-issue doc.
