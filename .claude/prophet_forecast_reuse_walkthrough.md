# Prophet forecast reuse: walkthrough (2026-12-23)

`run_prophet_forecast` already reused a ticker's fitted Prophet model for every cycle on the same last bar, but repeated
the prediction each time. It now saves the forecast in the artifact and returns it.

**Real Prophet 1.6, 20 synthetic series of 500 bars, one thread:** same-bar call 0.112 s before, 0.0016 s after; point
forecast difference 0.0.

**Live baseline to compare with after deploy** (`Forecasting phases` line, 253 symbols, 8 workers): `prophet=` 34-38 of
76-83 worker-seconds on a cycle with a warm cache. Artifacts from before the deploy hold no forecast, so the saving starts
after each symbol's first refit, on the first cycle of the next trading day's bar.

**Known and unchanged:** a model fit on a day's unfinished bar is reused until the next bar appears, so that day's later
prices do not reach the Prophet forecast. That was already so, and Prophet has weight 0 in the published forecast.

`.env.example` had persistence off and the Prophet weight at 0.25, against code defaults of on and 0.0. It now matches.
Existing `.env` files are not touched.
