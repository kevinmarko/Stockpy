# Rule Tests screen — walkthrough

**Where:** Strategies → Rule Tests (`/strategies/rule-tests`; `?study=` and `?tab=` are linkable).

**Left rail:** S2 (ATR stop A 2.5 / B 2.0 / C 3.5), S3 (entry rules A–G), S1 (entry-decision log),
each with its read state and a Paused chip.

**Study pane tabs**
- Overview: what the read still needs (entries or sessions, divergent pairs or weeks per arm,
  A-shadow agreement, weeks to the hard stop) and an arm table (rule, legs open/closed/lost,
  divergence, lost share). The Result column is locked until the read is frozen.
- Arms: each arm's rule values and its one difference from the control.
- Entries: one row per entry. Before the read: arms with a leg and open/closed/lost counts only.
  After the read: each arm's status and close reason.
- Pre-registration: the registered parameters and the doc's dated amendments.
- Results: locked notice before the read; the frozen verdict table after.

**Control room:** auto-adoption toggle (typed confirmation), adoptions so far and the cumulative
false-adoption bound, live control settings and pause reasons, the daily read job and a copyable
command, adoption history with preview-then-confirm rollback, and an activity log.

**Honesty:** unmeasured values say "unavailable" with a reason (e.g. lost share for an arm with no
legs). An unreadable ledger shows its error, never an empty table. No arm returns, differences or
"leading arm" appear before a frozen read; the detail endpoint itself withholds per-arm outcomes.

**Verified:** typecheck, 2,324 webapp tests, build; 513 targeted Python tests; browser against the mock
and against this branch's API on the real DB (S2's 7 real entries, S3 arms and amendments, S1 panel;
no console errors). The live run showed S3 "paused" only because that test API ran without `.env`.
