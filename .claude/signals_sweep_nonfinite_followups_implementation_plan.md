# Signals sweep follow-ups: non-finite inputs — implementation plan

Branch `signals-sweep-followups-nonfinite` from `origin/main` @ b2406cd2. Requested by the coordinating
session (relaying the operator: "make them do all their follow-ups") after #1460 merged. Small, latent
hardening in the same bug class #1460's review fixed (a non-finite value treated as a measured one).
Off-limits as before: real money, signal weights, any score change on VALID (finite) inputs — proven by
the same fixture sha256 as #1460.

## Confirmed on main (b2406cd2)
1. `signals/multifactor.py::_zscore_winsorize` drops NaN but keeps ±inf: one inf cell makes the
   cross-sectional mean/std non-finite and the degenerate-std guard returns NaN for EVERY ticker's
   z-score of that factor. Probe: one peer's `book_to_market=inf` moved S0's composite 0.692 -> 0.556.
   Graduated-degrade violation (one gap silences a whole factor).
2. `signals/multifactor.py::pre_compute`: an inf `Market Cap` is not NaN, so it is neither "unknown"
   (#1460 P3) nor microcap; it joins the population.
3. `signals/credibility.py::_score_authority(inf)` = 1.0 (full authority); `json.loads` accepts
   `Infinity`. (NaN followers already -> NaN -> #1460's floor weight.)

Reach: no known trigger. `processing_engine` filters pb/pe/market cap/quality inputs with
`_finite_or_none`; only `low_vol_score` checks `isnan` alone (an inf vol would pass). Sentiment followers
come from source JSON.

## Changes
1. `_zscore_winsorize`: ±inf is missing like NaN (masked before the stats); that ticker gets NaN for
   that factor, everyone else is scored on the finite cross-section.
2. Unknown-cap bucket = non-finite cap (NaN or ±inf), not only NaN.
3. `_score_authority`: a non-finite follower count is unmeasured (NaN), so the composite takes #1460's
   floor weight; finite counts unchanged.

## Not done (operator decisions / no trigger; listed in the PR)
Findings P5, P7, P8 and #1460's P3 choice (score unknown-cap names on the non-size factors).

## Tests / docs / verify
`tests/test_signals_sweep_nonfinite_followups.py` (fails on main). Known-issues write-up
`docs/known_issues/signals_sweep_nonfinite_inputs_2026_11.md` + README row; `docs/signals/multifactor.md`.
Targeted tests + `tests/test_no_iterrows_in_core_engines.py` + `local_ci.py --profile quick`; fixture
sha256 vs main. Draft PR.
