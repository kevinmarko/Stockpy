# Paper lab scoreboard: walkthrough
- Open Strategies, Experiments, then the Scoreboard button (or `/strategies/experiments?view=scoreboard`).
- Five sections; each row: what it tests, control, status, closed / open, sample, realized P&L, readable-on date.
- Realized P&L reads "—" with a reason for rule studies, labs and (until M1 freezes) module sleeves: the no-peek rules.
- A source that is down turns its section into a notice with the reason; unknown counts are dashes.
- Mock browser switch: `localStorage["stockpy.mock.lab_scoreboard"] = "degraded" | "empty"`.
- Screenshots (not committed): healthy, degraded, empty, 390 px variants from the Playwright check.
