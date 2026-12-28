# Meta-labeler primary_score parity: walkthrough

`scripts/train_meta_labelers.py` now trains on the score the live aggregator passes as
`primary_score`. The registered signal modules compute it; the script only rebuilds the inputs a
cycle on each event date would have had. Formulas, the NaN rule and the mismatches that remain are in
`docs/architecture/ml-and-reports.md`.

- Event sampling moved to `_sample_event_dates`, unchanged, so scores are computed at events only.
- Trained sides change where the old sign was wrong (a 12-month return between 0 and the risk-free
  rate; names near the middle of the cross-section), so labels and barriers change there too.
- In a panel with an odd number of names the median one scores exactly 0 live, so its events carry no
  direction and are dropped, from the fit and from the CPCV returns.
- Adding a 5-bar lookahead to the GARCH window makes both the parity and the perturbation test fail.
- No model retrained, `ml/registry.yaml` untouched, no live score changes.
