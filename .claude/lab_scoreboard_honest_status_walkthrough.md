# Scoreboard: honest lab status, price checks, retired S1 (walkthrough)

Every study was compared with the live scoreboard payload on 2026-12-26. All studies in progress already had a row
(L1 to L20, S2 to S6, M1's module sleeves, the forward tests, O1, A1, F1, F2). What was wrong:

- **"Collecting" on a study that never traded** (L8, L3). It is now "Not started" with the reason. Once a study's
  one-time gate decision exists, the row says that instead: waiting for its first fill day, or "Skipped" when it does
  not paper trade.
- **Price-jump warnings had no screen.** The lab section has a "Price checks" line: open days on heavily traded stocks,
  days that could not be judged, stocks checked and waiting, and the newest ten days. Nothing checked, unreadable and
  zero found each read differently.
- **S1 still looked active** on Rule Tests, the Strategy Report Card, the trade-quality settings note and the help text.
  It was retired on 2026-11-27. The server now also withholds its comparison for good.
- **A server folder path** in a decided study's reason is now just the file name. The unreadable-file message keeps the
  full path on purpose (a test pins it: the operator needs it to find the file).

Display only: no order, size, study rule, frozen read or setting changes. Two independent reviews; every finding was
fixed, except that the unreadable-file path stays, as above.
