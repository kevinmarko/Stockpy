# Maths and trading review fixes: walkthrough

One section per PR, newest last.

## PR 1: Kelly sizing with rare losses

**Problem.** The live size is the 5th percentile of 1,000 resamples of closed trades. A resample without a losing
trade scored 0, so a record with one or two losses in 30 got a size of 0 while a worse record got the cap. Three-loss
records were undersized too (0.07 instead of 0.13 in one example).

**Change.** `sizing/kelly.py::_resample_kelly` scores such a resample at Kelly's no-loss limit,
`min(cap, fraction * p)`. `validation/cluster_bootstrap.py::_kelly_from_sums`, a second copy of the same rule, follows.

**Proof.** `tests/test_kelly_rare_losses_2026_12.py`: the size never falls as wins replace losses; records whose
resamples all hold a loss are bit-identical to the old formula; a whole record without a loss still has no Kelly
size; one ruinous loss among small wins still sizes at 0; the report matches production.

**Effect.** Paper and advisory sizes rise only while the Kelly sample holds about three losses or fewer. No default, cap or gate
changed. Study S6 has a dated note, because its arm A logs the live weight.

**Checks.** Lint passed. `make ci`: 29,434 passed, 30 skipped, 0 failed. The quick gate's table is in the PR.
