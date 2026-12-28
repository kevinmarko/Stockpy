# Meta-labeler live features: walkthrough

The two primary meta-labelers now train on `ROC_6M`, `ROC_20`, `Vol_20`, `Vol_50` and `primary_score`,
all columns the live row carries, computed by the live functions. A model that needs anything else is
refused at startup, whatever `ml/registry.yaml` says. Definitions and the gaps that remain are in
`docs/architecture/ml-and-reports.md`.

- The old four features were absent live, so the model would have received 0.0 for each. The first
  failing test shows exactly that.
- `processing_engine.py` only moved four formulas into `short_window_price_metrics`; its output was
  compared bit for bit before and after on seven series, short histories and a missing bar included.
- Three older tests registered models with invented feature names or none. They passed only because
  nothing checked, and now use live column names.
- The saved pickles use the old features, so they are now refused twice: not deployable, and
  incompatible. No model was retrained and `ml/registry.yaml` is unchanged.
- `ml/forecast_backfill.py` trains `GARCH_Vol` on an EWMA and RSI on a simple mean while live uses
  GJR-GARCH and Wilder smoothing. Reported, not changed.
