# A ±inf signal input was treated as a measurement (2026-11)

**Status:** Fixed 2026-11-26 (branch `signals-sweep-followups-nonfinite`). **Latent: no known
trigger.** Follow-up to #1460 (signals sweep leftovers), same bug class as its review fixes: a
non-finite value treated as a measured one. Severity S4.

Regression tests: `tests/test_signals_sweep_nonfinite_followups.py` (17 tests; 11 fail on
`origin/main` @ b2406cd2, 6 are invariant guards: finite inputs unchanged).

**Scores on valid (finite) inputs are bit-identical:** the #1460 fixture hashes the same on
`origin/main` @ b2406cd2 and on the branch (aggregate `58322474…`, multifactor context `0e86cb8f…`,
credibility `4a81c32a…`).

## 1. One inf cell wiped a multifactor factor for the whole universe

`signals/multifactor.py::_zscore_winsorize` dropped NaN but kept ±inf. One inf made the
cross-sectional mean/std non-finite, and the degenerate-std guard then returned NaN for **every**
ticker's z-score of that factor. That is one gap silencing a whole factor (the graduated-degrade
rule). Probe: one peer with `book_to_market = inf` moved another ticker's composite from 0.692 to
0.556 (its value factor fell back to earnings yield alone).

**Fix:** ±inf is masked as missing before the statistics. That ticker gets NaN for the factor
(and averages its other factors, as for NaN); everyone else is z-scored on the finite cross-section.
A finite series is not touched.

## 2. An inf market cap joined the cross-section

#1460 made an unreported (NaN) market cap its own "unknown" bucket. An inf cap was neither NaN nor
below the microcap threshold, so it joined the population. The unknown bucket is now any non-finite
cap (NaN or ±inf).

## 3. +inf followers earned full credibility authority

`signals/credibility.py::_score_authority(inf)` returned 1.0 (`followers >= ceiling`); `json.loads`
accepts `Infinity`. A non-finite count is now unmeasured (NaN), so `score_document` gives #1460's
floor weight (0.1). `-inf` used to land on 0.1 authority; it is now unmeasured too. Finite counts and
`None` (neutral 0.5) are unchanged.

## Reach

No production trigger found. `processing_engine.calculate_fundamental_metrics` filters P/B, P/E,
market cap and the quality inputs through `_finite_or_none`; only `low_vol_score` checks `isnan`
alone, so an infinite realized volatility would pass. Sentiment follower counts come from source
JSON. This is hardening at the consumer so a future producer can't reintroduce the problem.
