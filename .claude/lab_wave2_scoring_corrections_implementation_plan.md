# Lab wave 2 scoring corrections: implementation plan (2026-12-08)

Source: the operator-requested `/code-review` of #1687 (four findings). Docs only, append-only dated
notes, made before any wave-2 code or read exists.

1. `docs/experiments/lab_README.md`: one dated correction note. Replace the uncorrected 14.3% / 43.1%
   bounds with the Holm ones (≤ 5% within wave 2; ≤ 10% across the two families, union bound); pin
   alpha's bootstrap to refit beta and alpha in every resample; state L13's cash-day handling; point to
   L11's split fix.
2. `docs/experiments/l11_net_issuance.md`: dated note, split check "20% or more" (catches 5:4).
3. `docs/experiments/l13_announcement_return.md`: dated note, raw d_t stays primary whatever the
   cash-day count; the coverage pass reports cash days.

Documentation-update step: the three files above are the whole change. No code, setting or registry
entry. Verification: `tests/test_lab_registry.py`, `tests/test_pilots_experiments.py`,
`tests/test_claude_artifact_naming.py`.
