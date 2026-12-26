# Lab scoreboard backtests: walkthrough

Plan: `lab_scoreboard_backtests_implementation_plan.md`. Every lab row now shows its finished backtest (outcome, yearly gap, each
check). F1 and F2 join the section #1785 added for O1 and A1; this branch's own O1 and A1 rows were dropped for that PR's fuller ones.

- **Outcomes:** passed, not passed, waiting on a check (a luck check is not final), no answer (the finished read could not measure it).
  Studies that will never be read (L10, a final data-check STOP) are "closed".
- **Luck checks** come from the last `lab_guards_log.jsonl` line for the same p-value, not the copy frozen with the read.
- **Reviews:** two independent ones (2026-12-23). No false pass and no leak found; every finding fixed (hidden survivorship
  warning, L10 and STOP states, L17's stricter bar, crashed gate runs, wording, a path in an error text, tests).
- **Checked on real data (2026-12-24):** all 15 saved reads and the guard log. No study passes; L3, L11 and L13 each fail only the
  random-strategy check; Holm is final in all three families.
- **Cost:** reading and parsing those files took 32 ms plus 1.4 ms for the log on the Mac, so nothing is cached.
- Defaults changed: none. No trading code, setting or study file changed.
