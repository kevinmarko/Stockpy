# Batch review 15 fixes: walkthrough

**The one that mattered (br001).** #1615 cut live `/quote` calls to symbols we might trade. It builds that set before this cycle's evaluation, from held, pipeline-actionable, last-cycle non-HOLD and queued symbols.

A symbol the advisory turns into a BUY for the first time this cycle is in none of those sets, so it was priced from its last bar close. That close became the queue intent's `decision_price`. The agentic Risk Manager vetoes a BUY when the live price has run more than 3% above the decision price. A stale, lower decision price therefore makes that veto fire more often, but a stale, higher one (the stock fell since the close) lets a real run-up pass.

The fix re-evaluates only non-HOLD, bar-priced recommendations on a live quote. That is a handful per cycle, so the saving from #1615 stays.

**#1617 (sleeves ledger) findings** only act after the 2026-12-07 switch. Before that, the sleeves ledger is empty and unread for entries. The theme is honesty under a broken sleeves ledger:
- withhold only the sleeve figures, never main's;
- keep exits running;
- never count an unknown dividend income as 0.

**br014 behavior change:** a failed income read now pends rule-arm entries for the cycle, even on main alone before the switch. That is the same fail-closed rule the other cycle-state reads already follow; it is paper-only.

**L10 (br006/br007):** decided before any return or coverage table was read. The stopped Mac run printed nothing.

**Open:**
- br015, webapp ledger awareness: sleeves PR 3, needed before 12-07.
- br016, a latent merge key.
- br017, a default-DB guard on three readers.
