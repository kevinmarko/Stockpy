# Research documents: what to build (implementation plan)

Source: two operator research documents of 2026-11-25 (strategy and forecasting ideas; a paper-lab test plan). Almost
every idea in them is already built, tested or registered (L1 to L16, S1 to S6, F1, F2, the naive forecast gate). Two
advisors reviewed them separately and both advised against a new strategy or forecaster now.

## Built here
1. **Nightly order** (`scripts/lab_scheduler.py`): the sleeve stage runs before the research reads, and again after them
   when a read froze. On 2026-12-23 long reads cost six sleeves their marks, so they could not trade.
2. **Paper book risk panel** (`pilots/paper_book_risk.py`, `GET /pilots/paper-broker/risk`,
   `webapp/src/components/paper/PaperBookRisk.tsx`): sector shares, sensitivities, independent bets, groups, and the
   entries the inert `MAX_CORRELATION` limit would have refused. Descriptive only.

## Not built, and why
- L17, retuned L1/L2/L4, meta-labelers on current primaries, sleeve risk budgets, new caps, macro timing: tested and
  failed, or already being measured by a running study.
- Turning on the correlation limit, or a stricter naive-gate test: operator decisions (they change live paper behavior).
- Delisted names and point-in-time sectors: a data project to scope with the operator before a fourth lab wave.

## Documentation
`docs/architecture/observability-and-apis.md`, `validation-and-signals.md`, `testing.md`, `docs/RUNBOOK.md`, a dated
housekeeping note in `docs/experiments/lab_README.md`, webapp help.

## Verification
Targeted tests, `scripts/local_ci.py --profile quick`, a browser check (desktop and phone width), then the live payload
on the Mac after deploy. No setting default changes.
