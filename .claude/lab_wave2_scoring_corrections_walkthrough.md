# Lab wave 2 scoring corrections: walkthrough (2026-12-08)

The `/code-review` of #1687 found that the wave-2 note's false-positive bounds (1 − 0.95³ ≈ 14.3%,
1 − 0.95¹¹ ≈ 43.1%) are the uncorrected rates. Holm at family α = 0.05 bounds any false adoption at
5% per family (the README's own guard (A)), so across the two families the bound is ≤ 10%. Those are
now the numbers to report beside every wave-2 read.

Three smaller gaps were closed in the same note so nothing is decided after data is seen: alpha's
bootstrap refits beta in each resample; L13 keeps raw d_t even though an arm can hold cash on a day
with no open position; L11's split check catches a 5-for-4 split (exactly 25%), which "more than 25%"
missed. All are append-only dated notes; nothing frozen or earlier is edited. No code changed.
