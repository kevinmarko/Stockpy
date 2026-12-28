# Meta-labeler live features: walkthrough

`scripts/train_meta_labelers.py` now trains only on columns the live row carries, computed by the live
code. The feature list, the gate and the mismatches that remain are in
`docs/architecture/ml-and-reports.md`.

- `processing_engine.close_only_indicators` is a pure move out of `calculate_technical_metrics`. Old and
  new output are identical on plain, short, flat, unsorted, tz-aware and NaN-bearing histories.
- A model trained before this change carries the old features, so it can no longer register even if its
  registry row said `deployable: true`. Both rows say `false`, so nothing changes live.
- Two older bootstrap tests used invented feature names on deployable models. They now use live names,
  because refusing invented ones is the point of the gate.
- No model retrained, `ml/registry.yaml` untouched.

## Reviews

Two independent reviews, no high-severity finding.

Fixed: the parity test now also covers the advisory path (`security_inputs_from_technicals`), which sizes
the Robinhood queue through its own mapping; the trainer checks its features before fetching prices; the
whitelist comment names both users of the columns.

Already there before this change, and fixing them would change live numbers, so they are documented in
`docs/architecture/ml-and-reports.md` and left for a separate decision: a NaN close or a young name reaches
a labeler as 0.0; the two live paths fill a missing RSI differently; live bars keep non-session dates; the
backfill trainer's `RSI_14` and `GARCH_Vol` use other formulas. None matters while no labeler is
registered. Settle the first before a retrained model could pass the gate.
