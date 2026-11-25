# Paper fill realism audit — implementation plan

Approved by the operator as the coordinating session's brief (2026-11-25); no plan mode.

## §0 Dependency check
- Base: `origin/main` @ `3c8ac6c` (extended-hours PR-1/PR-2 merged).
- Concurrent: `paper-stale-quote-reject-hygiene` edits the stale-quote reject block of
  `execution/fmp_paper_broker.py` (lines ~381-423). This branch keeps its broker edits to the
  submit_order preamble (FILLED-retry short-circuit) and the multi-leg branch only.
- Off-limits (operator items only): Robinhood queue, `execution/agentic_*.py`, risk-gate
  decisions, kill switch, `DANGEROUS_KEYS`, real-money defaults.

## Steps
1. Audit the nine questions with file:line evidence and fixture measurements →
   `.claude/paper_fill_realism_audit_2026_11_findings.md` (commit after the first pass).
2. Fixes, one commit each, most impactful first, each with a failing-before regression test in
   `tests/test_paper_fill_realism_audit_2026_11.py`, a `docs/known_issues/<name>_2026_11.md`
   write-up and README row:
   - F1 `data/paper_account_store.py`: reserve open stock-short proceeds from buy/short-open cash
     checks and `buying_power`.
   - F2 `execution/fmp_paper_broker.py` + store read helper: a FILLED coid retry returns the
     stored fill, no quote fetch, no event.
   - F3 broker multi-leg: book at the legs' net price; the limit bounds it.
   - F4 broker multi-leg: a leg without a real price rejects (no `limit / n`).
3. Larger items (splits, dividends, volume impact, touch-size cap) as proposals in the findings.
4. Docs: `docs/architecture/execution.md` (broker + store entries), `docs/architecture/data-layer.md`
   (store entry), `docs/known_issues/README.md`. CLAUDE.md/AGENTS.md: no rule changes needed
   (the "limit bounds a fill" and idempotency rules already state the intended behaviour);
   `Gravity AI Review Suite.py`: skipped, no review-suite surface changed.
5. Verify: targeted tests for every touched module, then
   `.venv/bin/python scripts/local_ci.py --profile quick`; table into the PR.
6. Draft PR to main; do not mark ready or merge.

## AGENT HANDOFF NOTES
- Sleeves/shadow legs/rule arms stay out of the freeze count and Kelly: no change to
  `_bridge_exclusion_reason` or `model_trade_policy`.
- F1 changes paper behaviour (buys funded only by short proceeds now reject) — disclose under
  "Paper behaviour changed".
