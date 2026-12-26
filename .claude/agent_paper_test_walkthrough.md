# Agent paper test (A1): walkthrough

What it is and its rules: `docs/experiments/a1_agent_picks.md`. How to run it:
`docs/RUNBOOK.md` §3.40. This page records the design choices in the runner.

**One quote for both arms.** `FMPPaperBroker` asks for a quote per order, so two
orders seconds apart could fill at different prices. The runner sets the broker's
`fill_quote_fn` to a per-cycle memo. All of the broker's age and validity rules
still apply to it.

**Volume cap per arm.** The broker's daily volume cap counts every strategy's
fills in a symbol, so the first arm's fill could shrink the second's. The runner
sets `cap_per_strategy`. Both hooks are off for every other caller.

**Risk gate per arm.** With the pooled $50,000 account, one arm's losses would trip
the heat and daily-loss checks for the other. Each arm has its own gate, account
view, positions and start-of-day equity. Before a pair is sent, both orders are
probed: a refusal by a check that is not about an account skips both.

**Pairs are not split.** Both order slots are taken before the first order, so the
rate limit and the deadline cannot fall between the two. If the first is not
filled, the second is not sent. A crash or an abandoned cycle can still fall
between them; the second arm then fills the same quantity later.

**Frozen plan.** `plan.json` holds both arms' quantities before the first order.
Order ids use one fixed time per session, so a resend is the same id and the
broker returns the stored fill. An unreadable plan blocks both arms; it is never
rebuilt.

**One unusable price holds both arms.** A name held by one arm with no live quote, or
not checked for splits today, makes only that arm's account unmeasurable, so only
that arm would be refused. The runner holds the entries of both until a later cycle.
Exits and the agent's sells still run.

**Blinding.** Risk-check texts state equity, heat and loss. The arms' gates use
`redact_reasons`, which keeps the check's name only (result, log, block log, no heat
alert). The start-of-day equity log line withholds the amount for this ledger.

**Fill log.** `fills.json` is completed from the ledger each cycle (last 10 days), so
a process killed after a fill leaves no gap.

**Cash.** The start cash is recorded in the ledger's own `agent_study` table when it
is seeded, never read from the setting later. The store has one cash row. An arm's cash is its start cash plus realised
P&L and paid dividends, minus open cost and open entry fees. The two must add up to
the row, or neither arm enters.

**Splits.** The store rescales entry price and entry ATR together. The stop, every
sale (`_Cycle.sell` is the only path), the account view and the mark all wait until the name's splits were checked that day, so
a split not applied yet is not read as a fall. Once checked, the stop is evaluated
without the shared rule's below-50% guard, which would switch it off in a crash.

**No leak to the agent.** Names held only by the twin can appear in the observe-only
rows. The packet takes only the picks arm's own names from there, without a score.

**Changed defaults.** `AGENT_PAPER_ENABLED` ships on; nothing trades before
2027-01-04.
