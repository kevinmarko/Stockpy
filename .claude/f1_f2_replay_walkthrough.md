# F1/F2 forecast replays: walkthrough

## What runs

`python -m scripts.lab_forecast_replay --coverage-only` counts what would be
scored. `--read` is refused before 2027-01-15; from then it loads bars through
the lab's loader, fetches dividends for F2, fits one GJR-GARCH per name per
month (shared by both studies) and writes each result once.

## Things that are easy to get wrong

- **The baseline is not EWMA.** The live sigma is GJR-GARCH.
- **arch's `forecast()` uses its own backcast**, computed from residuals about
  the fitted mean, not the one the optimizer started with. Using the other one
  moved the 10-day variance by about 1 part in 100,000; the parity test pins it.
- **The Monte Carlo drift is usually zero before the dividend shift**, because
  `shrink_drift` drops a mean that is not clearly non-zero. A lookahead test on
  the drift needs a trending perturbation to be able to fail.
- An outcome of a band is used only after it has fallen due (strictly before
  the day), for both the widening factor and ACI.

## Running the read (2027-01-15 or later)

On the Mac, once, off hours, single process. Run `--coverage-only` first. Exit
codes: 0 done, 1 not frozen (reason printed), 2 too early, 75 FMP job refused.
