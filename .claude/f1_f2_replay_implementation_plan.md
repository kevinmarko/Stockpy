# F1/F2 forecast replays: implementation plan

Approved by the operator on 2026-12-23 (option A: F1's baseline is the live
GJR-GARCH estimate). Plan doc: https://claude.ai/artifact/R9xaBq9wUviRwDq7pTzDNE

## Goal

Build the replays registered in `docs/experiments/f1_volatility.md` and
`f2_bands.md` so they can be read once on 2027-01-15, with every method choice
written down before any real data is read.

## Files

- `validation/lab_forecast.py`: pure rules (forecasters, loss, tests, bands).
- `scripts/lab_forecast_replay.py`: runner (coverage-only, date-locked read,
  write-once).
- `tests/test_lab_forecast.py`, `tests/test_lab_forecast_replay.py`.
- Docs: both study files (dated notes), `lab_README.md`,
  `docs/architecture/validation-and-signals.md`, `testing.md`.

## Not in scope

The live shadow tables (`vol_forecasts`, `band_calibration`), any change to the
live forecast, sizing or the dashboard's bands.

## One change from the approved plan

The plan said dividend dates would come from L16's export. That export ends
before 31 December, so the replay fetches `/dividends` itself (one call a name)
inside an admitted FMP job.
