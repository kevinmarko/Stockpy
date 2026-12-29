# A1: does an AI agent pick better than the score?

Status: registered 2026-12-22, before any data. Collecting starts 2027-01-04.
Paper only. Template: [README.md](README.md). Outside `MAX_ACTIVE_STUDIES`
(it uses its own ledger and no main_pipeline entry).

## Question

Given the same buy candidates, cash, limits and exits, does an AI agent that can
search the web choose stocks with a higher net return than taking the highest
scores?

## Evidence source

Two sleeves on the separate agent ledger (`execution/paper_agent_ledger.py`):
`agent/picks` and `agent/twin`, $25,000 each. Runner `execution/agent_paper.py`
(`AgentPaperStep`), launcher `execution/agent_paper_launch.py`, rules
`execution/agent_paper_rules.py`.

Each session the first regular-hours cycle freezes a packet: the pipeline's BUY
and STRONG BUY names with a price and a score, top 40 by score, with fixed
numeric indicators. A timer asks the agent for one valid answer,
last at 14:00 ET (11:00 on a half day): at most two answers that fail the checks, and at
most 18 launches in all, one per timer tick (an outage or timeout uses a launch, not an
answer). A valid answer that could not be saved is not asked for again. The first
later cycle with a valid answer, before 15:45 ET (12:45 on a half day), fills both
arms.

## Arms

| Arm | Buys | Extra sells | Role |
|-----|------|-------------|------|
| `agent/twin` | highest score first, ties in a fixed order drawn from the date and symbol (sha256), until a limit binds | none | control |
| `agent/picks` | up to 3 packet names the agent names, or none | the agent may sell its own holdings | treatment |

The one thing that differs is who chooses. Both arms:

| Rule | Value |
|------|-------|
| Position | $2,400 at entry, fractional, long only, no adds |
| Limits | 10 positions, 3 new per session, 3 per sector (no sector = its own bucket) |
| Shared exits | pipeline exit signal (SELL, TRIM, RISK REDUCE, AVOID), or a stop 2.5 x the entry ATR below entry |
| Re-entry | a name sold today is not bought back today |
| No valid decision that session | no entries in either arm; shared exits still run |
| Model | `opus`, the model that answered is recorded with every decision |

Changing the prompt, the model alias or any rule above ends this study and starts
a new one.

**Keeping the arms comparable.** Both plans are frozen before the first order. One
quote per symbol per cycle prices both arms. A symbol both want is checked for
both before either order goes out, and is skipped in both when it has no usable
quote or a check that is not about one arm's own account refuses it. When a name
held by **either** arm has no usable price (no live quote, its splits not checked
that day, or a price below half its entry that is not confirmed yet), **neither** arm enters that cycle; both are tried again next cycle. A
planned buy whose pipeline signal has since become an exit signal is skipped in
both arms. The arm that
goes first alternates by date. Cash, risk checks and the volume cap are counted per
arm, so neither arm can use up the other's room.

## Primary metric

d_t = daily net return of `agent/picks` minus daily net return of `agent/twin`,
from the end-of-session marks (`OUTPUT_DIR/agent_paper/marks.jsonl`). Returns
include costs and dividends. Each arm starts at $25,000, recorded in the ledger
when it is seeded; changing `PAPER_AGENT_ARM_CASH` later moves nothing.

**Usable marks.** A mark is usable only when both arms have a NAV. An arm has none
when a name it holds has no quote from that day, or was held overnight and not
checked for splits that day, or is priced below half its entry and not confirmed yet. Neither has one when the arms' cash does not add up to
the ledger's. Later cycles that day try again until both arms have a NAV; that mark is
never replaced, and the last line of a date is its mark.

**Null days.** With usable marks numbered k = 1, 2, ...,

d_k = NAV_picks(k) / NAV_picks(k-1) - NAV_twin(k) / NAV_twin(k-1)

and NAV(0) is the seeded $25,000. A session with no usable mark gives no
observation. The next d_k covers the whole span since the last usable mark, over
the same dates for both arms, as one observation. It is not divided by the number
of days, and no missing NAV is filled in or estimated. The read reports how many
sessions were null, why, and how many d_k span more than one session.

## Secondary metric: the same exposure

The agent may hold cash while the twin fills up to 10 names, so d_k mixes how much is
invested with which names are chosen. The secondary metric removes the first part:

a_k = r_picks(k) - (e_picks / e_twin) x r_twin(k)

r is an arm's NAV return over the same span as d_k. e is an arm's invested share at the
previous usable mark, 1 - (cash + accrued dividends) / NAV. It compares the agent with the
twin scaled to the agent's exposure. When the agent is the more invested one the ratio is
above 1, a twin on borrowed money at no interest. A span with e_twin below 30% (the
first days) gives no a_k; the read reports how many, and the largest ratio used. Exposure changes inside a span (a
buy before the mark) are not adjusted for. Same bootstrap and thresholds as d_k. The read
also reports both arms' average exposure.

## Exploratory only

Turnover, holding period, overlap of the two books, drawdown,
and the result of the agent's own sells.

## Unit of analysis and inference

One d_k (one trading day, unless null days precede it), paired. Moving-block bootstrap of the mean of d_k, 20-day blocks,
10,000 draws, one-sided (`validation/lab_stats.py::moving_block_bootstrap_mean`).

## Minimum n, with the power math

At the one-sided 0.75% level used at each look (see the decision rule) and 80% power the detectable gap is
(2.432 + 0.842) x TE / sqrt(years), where TE is the yearly standard deviation of
d_t. TE is assumed, not measured; the days are treated as independent.

| Assumed TE | After 252 sessions | After 504 sessions |
|-----------:|-------------------:|-------------------:|
| 6% | 19.6% a year | 13.9% a year |
| 10% | 32.7% a year | 23.2% a year |
| 15% | 49.1% a year | 34.7% a year |

The books hold at most 10 names from the same short list, so 10% is the planning
value. **One year can only detect a very large gap; the likely result is
inconclusive.** The study is worth running for the operating record and to rule
out a large harm or gain, not to measure a small edge.

**Planned n: 252 usable paired returns (d_k).** Null sessions do not count, so each
one moves the read a session later.

## One fixed-horizon read

- Health check after 63 usable marks: operations only (decisions made, missed
  days, rejects, fills, unpriced marks). No arm's value.
- Verdict after 252 usable paired returns: about 2028-01-04, later with null days.

Until then `python -m execution.agent_paper status` shows operations only, the API
refuses `?ledger=agent`, and logs, `fills.json` and `status` name the check that
refused an order without its figures (they would show an arm's equity or loss).
`marks.jsonl` and the ledger do hold the values: do not open them.

## Decision rule

A mean **passes** at a look when it differs from 0 with one-sided p < 0.0075, and its
sign is the direction. Look 1 is at 252 usable d_k. Look 2 is at 504, on all of them
together. a_k uses the same dates; missing a_k are dropped, and if more than 20% are
missing a_k does not pass. The first row that applies decides:

| At a look | Outcome |
|---|---|
| Fewer than 80% of all sessions since the start had a valid decision that became a plan (an answer too late to trade does not count) | Inconclusive, whatever the p-values |
| d_k and a_k both pass, same direction | Final: the agent picks better (or worse) than the score |
| Only d_k passes, or a_k passes the other way | Final: the agent did better (or worse), not shown to be picking; exposure may explain it |
| Anything else, including only a_k passing | Inconclusive |

Inconclusive at look 1: continue unchanged to look 2 and say that it is a second look.
Inconclusive at look 2 is the final answer. There is no third look.

**Why 0.0075.** There are two directions and two looks. In 8,000 simulated studies with
no true difference (independent normal days), this bootstrap gave a false d_k verdict in
4.9% with 0.0075, against 8.3% with 0.0147, the textbook Pocock level: with about 13
blocks a year it rejects a little too often. Days that depend on each other can raise it.

Whatever the outcome, nothing is adopted automatically: no setting, live order or
main_pipeline rule follows from this study.

## Limits

- **The model can change.** `opus` is an alias. The provider can point it at a new
  model during the year. The name returned with each answer is stored
  (`model`, `model_source`), so a change is visible but not prevented.
- **Not replayable.** Web results change by the minute, so no decision can be
  reproduced, and there is no backtest. The prompt hash and packet are kept.
- **Both arms start from the pipeline's list.** The study measures choice within
  that list, not stock finding.
- **The agent may sell and the twin may not.** d_t is choice of entries plus the
  agent's sells together.
- **A cycle can be cut between the arms** (a crash, or an abandoned cycle). The
  second arm then fills the same quantity on a later cycle at a later price.
- **Limits of one book bind only that arm.** An arm down more than 2% on the day or
  6% on open positions gets no new entry while the other still can. This is part of each arm's result.
  These limits, a position limit that never binds (100%), at most 0.5% of an arm's value
  unpriced, and market hours only are constants of this study, not main-account settings.
- **No regime veto.** Like every paper sleeve, both arms skip the `hmm_regime` and
  `macro_kill_switch` checks, except that nothing is bought while macro data is
  missing. This needs `FORWARD_TEST_SKIP_REGIME_GATES` and `MACRO_REGIME_GATE_ENABLED` to
  stay on; turning either off changes both arms alike and must be noted here with its date.
  The global kill switch still stops everything.
- **No replacement** when a planned name has no quote: both arms may hold fewer
  names than the limits allow.
- **A name with no ATR** gets no stop, in both arms. The stop is also skipped on a
  day the ledger could not check that name for splits; its
  signal exit waits too (next point). Once splits are checked the stop also fires on a fall
  of more than half, after the confirmation below.
- **A price below half the entry needs a second look.** It may be a bad print, so until a
  later cycle, at least 5 minutes on and after the split check, sees such a price again in a
  different quote, neither arm sells that name,
  has a NAV or enters. A real crash is therefore sold a cycle later (about an hour);
  one first seen after the close leaves no mark that day. A
  bad print repeated in a new quote still counts. If either arm wants to buy such a
  name (the other holds it), the plan is not frozen until the price is confirmed or normal
  again; if that never happens before the cutoff, neither arm enters that session and
  the agent's own sells of that session are not placed.
  A price with no quote time (a fallback source) confirms nothing. Not guarded: a bad low print on a name
  nobody holds yet, and a bad high print on a holding. An unconfirmed agent's sell expires with its session.
- **No sale before the split check.** A name held overnight by either arm is not
  sold by either arm, for any reason, until its splits were checked that day: after
  a 10-for-1 split the old share count at the new price would book a false loss of
  about 90%. The sale is deferred with a reason and tried again each cycle. An
  agent's sell is good for its session only and is then reported as expired; an exit
  signal is simply read again the next day. The packet shows no price or return for
  such a holding.
- **A split the ledger refuses to apply** still counts as checked, so that name could
  be sold on its old share count. The ledger refuses one only when a position has no
  entry time or order, or its fills cannot be reconstructed; it logs an error saying
  operator review is needed.
- **One unpriced holding stops both arms' entries.** A halted name held by one arm
  can keep both out for days. That is deliberate: otherwise only the arm holding it
  would be blocked.
- **Marks** use each name's last quote stamped that day, at the first cycle from
  15:45 ET that can value both arms (a later cycle that day retries a mark without a NAV), so the mark time varies with the daemon's schedule. With no cycle
  after 15:45 there is no mark that day.
- **Turning it off stops exits too.** `AGENT_PAPER_ENABLED=False` opens no ledger:
  positions are held without exits or marks until it is turned on again.
- One year, one market regime.

## Isolation

The arms trade only their own ledger. Their trades never reach the main account,
the paper track record, Kelly, `transactions_store` or main_pipeline's risk
context (`tests/test_agent_paper.py`, `tests/test_paper_agent_ledger.py`).

## Dated notes

- 2026-12-29: before any data, after a code review. (1) Candidates take the action from before
  the macro kill switch turned a BUY into HOLD, when the arms skip that check and the cycle's
  macro data is measured: "No regime veto" now holds for the signal too, as for the main paper
  account. (2) The account heat limit is not a regime veto: while the main account is over it,
  its BUYs read "AVOID (HEAT LIMIT)", so neither arm gets new candidates. (3)
  `MACRO_REGIME_GATE_ENABLED` is off on the live Mac, so only a recession or credit-event
  reading changed signals there; the refusal to buy on missing macro data no longer depends on
  that setting (the "needs ... to stay on" sentence above concerns the regime veto only).
- 2026-12-23: before any data, after a second review: seeded tie order, study-own loss limits,
  the secondary metric and its role in the verdict, the threshold for two looks (and the power
  table), the earlier last ask, answers and launches counted apart, retried marks, the
  confirmation of a price below half the entry, and unused answers not counted as valid.

- 2026-12-22: before any data, after review: the usable-mark and null-day rules,
  the entry hold for both arms, the wait for the split check before any sale, the skip on an exit signal and the frozen starting
  cash were added.
- 2026-12-22: registered. The read script for the verdict is not written yet; it
  must follow this file.
- 2026-12-27: before any data, how the read is computed (`scripts/paper_study_reads.py`); no rule changes. It runs in the nightly
  pass and uses exactly the first 252 usable d_k (504 at look 2), however late it runs. "All sessions since the start" are the NYSE
  sessions from 2027-01-04 to the date of the last mark used; a session had a decision that became a plan when its `plan.json`
  exists. The first d_k has no a_k, because neither arm held anything before it.
