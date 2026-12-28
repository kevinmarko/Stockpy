# Meta-labeler missing inputs: walkthrough

A meta-labeler with a missing input now answers "unmeasured" (NaN) instead of scoring 0.0, and stays out
when its signal has no view. The rule table is in `docs/architecture/ml-and-reports.md`.

- No live change today: no meta-labeler is registered. Old and new output of both aggregator paths were
  identical on a 12-name universe with short histories and missing closes.
- `tests/test_production_steps_input_coverage.py` pinned the old rule (a gap and 0.0 give the same
  composite). It now pins identical decisions with no labeler, and the new rule with one.
- No model retrained, `ml/registry.yaml` untouched, no setting added.

## Reviews

Two independent reviews found no correctness bug in the runtime change. Fixed from them:

- Tests added for three regressions nothing caught: `evaluate_security` no longer forwarding `rsi_14`; the
  batch path pairing a name with another name's score; a raising labeler with a low placeholder confidence.
- `MetaLabeler.fit` accepts an object column holding None again.
- Docs state what is still filled before a labeler sees it (`RSI_2`, `SMA_5`, advisory `forecast_price`), and
  that the backfill bridge trains a 0 score as a wrong pick.

Left alone: a score given as a numeric string scores differently on the two paths. It predates this change and
no module returns one.
