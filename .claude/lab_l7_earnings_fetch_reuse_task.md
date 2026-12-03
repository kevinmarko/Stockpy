# L7 `/earnings` fetch reuse: task tracker (batch review 17 br006 follow-up)

- [x] Read the fetch path (`snapshot_l7_estimates`, `_l7_loader`, `_l7_rows`, `load_symbol_cache`, `fetch_earnings_rows`).
- [x] Step 0, measure: FMP byte ledger read on the operator's Mac (read-only). See the walkthrough: no real nightly L7 pass has run on live yet, so the nightly baseline is a projection from measured per-call cost; the reduction is measured by a replay on the real cached rows.
- [x] Plan approved (plan mode), documentation step scoped in it.
- [x] `validation/lab_events.py`: `L7ReuseParams`, `l7_max_age_days`, `l7_refetch_reason`, `l7_reuse_plan` (pure).
- [x] `scripts/lab_sleeve_build.py`: `l7_events_store.json` read/write, `_l7_rows` reuse, fetch stats in the `estimates_snapshot` event.
- [x] `tests/test_lab_l7_fetch_reuse.py` (policy, byte-identity, perturbation with a mutation check, failure paths, call count).
- [x] Docs: l7 study note, lab_README note, FMP_INTEGRATION section 24, validation-and-signals, testing.md.
- [x] Targeted tests and the lab family green.
- [ ] `make local-ci ARGS="--profile quick"`: result pasted in the PR.
- [ ] Draft PR; merge held until after a nightly pass; then `deploy-and-verify`, then the live before/after ledger numbers.
