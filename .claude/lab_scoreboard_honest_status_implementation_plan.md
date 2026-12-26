# Scoreboard: honest lab status, price checks, retired S1 (plan)

Operator request, 2026-12-26: "Make sure it's all built out and ... all built into the UI so we can view and look at it."

Every study was compared with the live scoreboard payload. All studies in progress have a row. Four gaps, all on
existing screens (no new screen, no trading, sizing or study rule changes):

1. A lab arm that has never traded reads "Collecting" (L8, L3). It should read "Not started", with the reason.
2. The price-jump warnings (#1766) are visible only in a push and a command line. Show them in the lab section.
3. S1 was retired on 2026-11-27, but Rule Tests still says "Gate not met".
4. A decided rule study's reason shows a server folder path. Show the file name only.

Docs: `docs/architecture/observability-and-apis.md`, `docs/architecture/webapp-and-gui.md`.
Checks: mapped tests, quick gate, a browser check, two independent reviews.
