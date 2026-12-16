# L11 phase 1: net-issuance coverage pass (implementation plan, 2026-12-16)

Scope: the **coverage-only pass** for lab group L11 (`docs/experiments/l11_net_issuance.md`), the first
code for that group. It computes no return, builds no book, adds no sleeve, scheduler entry, setting
or webapp surface, and cannot trade. Approved by the operator on 2026-12-16 ("Let's do both") as the
next step after the registration (#1687). Tier: "Everything else" (a lab runner), so this plan, a PR,
and the quick local-ci gate.

## What the study file fixes (not changed here)

* S_new: latest share-count filing filed on or before the signal day, at most 400 days old.
* S_old: latest filing filed on or before (S_new filed − 330 days), and not before (S_new filed − 455
  days). Splits between the two filing dates scale S_old (detected from as-traded vs adjusted closes,
  threshold tightened to "20% or more apart" by the dated note of 2026-12-08); an undeterminable split
  leaves the name unmeasured. |ln(S_new / S_old adjusted)| above 1.0 is an outlier and left
  unmeasured, counted at every rebalance.
* STOP rule: a year is usable if at **every** quarterly signal that year at least 50% of the universe
  is measured. Stop before any return if fewer than 8 usable years, or fewer than 25 names ranked (a
  measured name in a sector peer group) in the median quarter.

## Choices the study file leaves open (fixed in a dated note before the pass runs on real data)

1. **Data start 2005-01-01**, so the pass reuses the existing `from2005` bars cache (no new FMP bulk
   download) and the first 2010 pairs have bars back to their 2008-2009 filings for the split check.
   Early years (no XBRL) simply show as unmeasured.
2. **"Median quarter" is the median over quarterly signals in usable years**, never over all quarters:
   pre-XBRL quarters would drag a median over every quarter to zero and stop the group for a reason
   that says nothing about the signal.
3. **Cover-page multi-class screen applies** (as L8; a name with more than one dei count in either
   filing is unmeasured). **FMP's market-value cross-check is not applied** in the coverage pass: it
   checks S_new's level only, needs a second vendor fetch, and whether the books use it is a method
   question for the operator. The pass reports how often S_new and S_old come from different
   namespaces (dei vs us-gaap), as a diagnostic only.
4. Split threshold: the as-traded/adjusted move ratio at or beyond 1.2 either way (inclusive, so a
   6-for-5 split is caught as well as 5-for-4 and 4-for-3).

## Files

* `validation/lab_issuance.py` (new, pure): `L11Params`, `trim_companyfacts` (share concepts only),
  `issuance_asof`, `issuance_inputs_asof`, `l11_coverage`, `coverage_by_year`, `usable_years`,
  `stop_verdict`. Reuses `lab_value.share_count`, `lab_quality.split_index`, `sector_peer_groups`.
* `scripts/lab_backtest.py`: append-only L11 block (`STUDIES`, `STUDY_FILES`, `DEFAULT_STARTS`,
  `COVERAGE_STUDIES`, `COVERAGE_ONLY_STUDIES`), `l11_universe`, `edgar_fetch_issuance_facts`,
  `run_l11_coverage`, `issuance_coverage_lines`, and the `main()` branch. Without `--coverage-only`
  the study refuses to run (books are a later PR). It never freezes.
* Tests: `tests/test_lab_issuance.py` (rules, known answers, split handling, the STOP rule, a
  lookahead perturbation with a mutation check) and runner cases in
  `tests/test_lab_backtest_coverage_studies.py`.
* Not touched: the registry (its L11 row stays `backtest_only` with no arms), the scheduler, eligibility,
  sleeves, pilots, webapp. Nothing is added to `GROUP_ORDER`, so no nightly pass runs it.

## Documentation step

* `docs/experiments/l11_net_issuance.md`: dated note (append-only) fixing the four choices above.
* `docs/experiments/lab_README.md`: dated note (append-only), one paragraph.
* `docs/architecture/validation-and-signals.md` (lab section) and `docs/architecture/testing.md`: one
  line each. `.claude/lab_l11_phase1_coverage_{task,walkthrough}.md`. CLAUDE.md unchanged (no rule,
  command or top-level fact changes).

## Verification

Targeted `tests/test_lab_issuance.py`, the `tests/test_lab_backtest*.py` family and
`tests/test_lab_registry.py`; then `make local-ci ARGS="--profile quick"`. The real coverage pass
needs the operator's Mac (price_bars database, the `from2005` bars cache, SEC access), so it is run
there afterwards with a dated note of its result; the STOP rule is applied to that output, not here.
