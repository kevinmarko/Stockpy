# Lab wave 2 registration: implementation plan (2026-12-08)

Operator decision of 2026-12-08 (decision card "Top 3, scoring fixes first"): draft pre-registrations for
the top three groups from the new-strategy shortlist, with the scoring amendments first. Source of the
ranking: the shortlist doc plus independent reviews by Fable and Opus (read-only advice, nothing built).

## Scope (this PR)

Docs and registry metadata only. No books, runner, scheduler entry, sleeve or setting.

1. `docs/experiments/l11_net_issuance.md`, `l12_residual_momentum.md`, `l13_announcement_return.md`:
   full study template, backtest only (the L10 precedent), every choice fixed before any data is read.
2. `docs/experiments/lab_README.md`: three index rows and one dated note (operator decision, the wave-2
   Holm family of three, the primary-metric rule for risk-changing arms, the lottery-guard definition,
   what is unchanged). Append-only; no frozen read, rule or date of L1 to L10 changes.
3. `execution/lab_registry.py`: three backtest-only `LabStudy` entries (`tests/test_lab_registry.py` fails a
   study doc with no entry). No arms, so the 15-arm cash table and eligibility are untouched.

## Documentation-update step

`docs/experiments/*` and `lab_README.md` above. `CLAUDE.md`/`AGENTS.md`: no rule or top-level fact changes.
`docs/architecture/*.md`: the lab section does not list L10 either, so nothing to extend until code exists.

## Out of scope (separate PRs, each needs the operator's go-ahead as a new strategy)

Phase 1 code for each group (books in `validation/lab_*.py`, `scripts/lab_backtest.py` study, coverage-only
pass, lookahead perturbation test, scheduler entry), and the code for the amended guards
(`scripts/lab_guards.py`: 200-draw lottery on alpha, measured/unavailable label).

## Verification

`tests/test_lab_registry.py`, `tests/test_pilots_experiments.py`, `tests/test_lab_l10_coverage.py`, the
`tests/test_lab_*.py` family, and `make local-ci ARGS="--profile quick"` (runtime tier: `execution/`).
