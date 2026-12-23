# Prophet forecast reuse: task

- [x] Save the forecast with the model and reuse it on the same bar
- [x] Tests: same bar, new bar, other horizon, unusable saved value, non-finite, `persist=False`
- [x] Real Prophet check: same point forecast, timing
- [x] Architecture doc
- [x] After deploy: compare `prophet=` in the `Forecasting phases` log line
  Live, 2026-12-23: `prophet=` 36.12 s at 09:03 ET (old saved models), 74.68 s at 10:03 (new bar, ~252 refits),
  10.21 s at 11:03 (reuse, ~20 refits). Step wall 18.34, 23.49 and 16.60 s: about 2 s less per repeat cycle,
  since the work is spread over 8 workers.
